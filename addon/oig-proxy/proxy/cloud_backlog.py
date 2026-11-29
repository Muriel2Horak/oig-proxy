"""Persist frames awaiting delivery to the cloud."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
import logging
import sqlite3
from typing import Any, TypeVar


_Result = TypeVar("_Result")
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class BacklogEntry:
    """One committed frame, retaining its original bytes and origin."""

    sequence: int
    device_id: str
    frame: bytes
    attempts: int = 0


@dataclass(frozen=True)
class NackOutcome:
    """Result of retiring one rejected head and possibly its frozen suffix."""

    removed: bool
    abandoned_remaining: int | None = None


class CloudBacklog:
    """A durable SQLite FIFO for each device."""

    def __init__(self, path: str) -> None:
        self._path = path
        self._connection: sqlite3.Connection | None = None
        self._lock = asyncio.Lock()
        self._operations: set[asyncio.Task[Any]] = set()
        self._queued_devices: set[str] = set()
        self._pending_writes: Counter[str] = Counter()
        self._refresh_tokens: dict[str, int] = {}

    @property
    def available(self) -> bool:
        """Report whether storage opened successfully."""
        return self._connection is not None

    @property
    def pending(self) -> bool:
        """Check whether any device has queued measurements."""
        return bool(self._queued_devices or self._pending_writes)

    def pending_for(self, device_id: str | None) -> bool:
        """Check for queued or committing measurements from this device."""
        return device_id is not None and (
            device_id in self._queued_devices or device_id in self._pending_writes
        )

    async def open(self) -> None:
        """Open the database and load the pending state before serving traffic."""
        await self._run(self._open, on_success=self._restore_cache)

    async def close(self) -> None:
        """Complete outstanding operations and release the database connection."""
        await self._run(self._close, on_success=self._clear_cache)

    async def put(self, device_id: str, frame: bytes) -> None:
        """Commit the original frame once per device while it remains queued."""
        await self._run(
            lambda: self._put(device_id, frame), pending_device=device_id,
            on_success=lambda _: self._queued_devices.add(device_id),
        )

    async def oldest(self, device_id: str) -> BacklogEntry | None:
        """Read a device's oldest frame without removing it."""
        return await self._run(lambda: self._oldest(device_id))

    async def reserve_attempt(self, device_id: str, sequence: int, limit: int) -> int | None:
        """Commit a scoped FIFO-head attempt before the caller starts network I/O."""
        return await self._run(lambda: self._reserve_attempt(device_id, sequence, limit))

    async def discard(self, device_id: str, sequence: int) -> bool:
        """Retire only this device's exact FIFO head, keeping pending state consistent."""
        return await self.acknowledge(device_id, sequence)

    async def acknowledge(self, device_id: str, sequence: int) -> bool:
        """Remove only the acknowledged head of the specified device's FIFO."""
        outcome = await self._retire(device_id, sequence, None)
        return outcome.removed

    async def discard_nack(self, device_id: str, sequence: int, limit: int) -> NackOutcome:
        """Count a terminal NACK once and abandon the batch when the streak reaches the limit."""
        if limit < 1:
            raise ValueError("Replay NACK streak limit must be positive")
        return await self._retire(device_id, sequence, limit)

    def recovery_refresh_token(self, device_id: str) -> int | None:
        """Return the durable pending refresh token for the device."""
        return self._refresh_tokens.get(device_id)

    async def claim_recovery_refresh(self, device_id: str, token: int) -> bool:
        """Consume this exact token before sending a single recovery refresh."""
        operation = asyncio.create_task(self._change_recovery_refresh(device_id, token, pending=False))
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            # Cancellation of the poll happens before its SA can be written.
            try:
                if await operation:
                    await self.restore_recovery_refresh(device_id, token)
            except (OSError, sqlite3.Error):
                _LOGGER.exception("Could not undo cancelled archive refresh claim")
            raise

    async def restore_recovery_refresh(self, device_id: str, token: int) -> bool:
        """Let the claimant restore an exact token if sending was never attempted."""
        return await self._change_recovery_refresh(device_id, token, pending=True)

    async def _change_recovery_refresh(self, device_id: str, token: int, *, pending: bool) -> bool:
        changed, _ = await self._run(
            lambda: self._set_refresh_pending(device_id, token, pending),
            on_success=lambda result: self._cache_refresh(device_id, result[1]),
        )
        return changed

    async def _retire(self, device_id: str, sequence: int, nack_limit: int | None) -> NackOutcome:
        def update_cache(result: tuple[NackOutcome, bool, int | None]) -> None:
            if result[1]:
                self._queued_devices.add(device_id)
            else:
                self._queued_devices.discard(device_id)
            self._cache_refresh(device_id, result[2])

        outcome, _, _ = await self._run(
            lambda: self._retire_head(device_id, sequence, nack_limit), on_success=update_cache,
        )
        return outcome

    def _cache_refresh(self, device_id: str, token: int | None) -> None:
        if token is None:
            self._refresh_tokens.pop(device_id, None)
        else:
            self._refresh_tokens[device_id] = token

    def _restore_cache(self, snapshot: tuple[set[str], dict[str, int]]) -> None:
        devices, refreshes = snapshot
        self._queued_devices.update(devices)
        self._refresh_tokens.update(refreshes)

    def _clear_cache(self, _: None) -> None:
        self._queued_devices.clear()
        self._refresh_tokens.clear()

    async def _run(
        self, operation: Callable[[], _Result], *,
        pending_device: str | None = None, on_success: Callable[[_Result], None] | None = None,
    ) -> _Result:
        async def serialized() -> _Result:
            try:
                async with self._lock:
                    result = await asyncio.to_thread(operation)
                    if on_success is not None:
                        on_success(result)
                    return result
            finally:
                if pending_device is not None:
                    self._pending_writes[pending_device] -= 1
                    if not self._pending_writes[pending_device]:
                        del self._pending_writes[pending_device]

        # A cancelled caller cannot interrupt SQLite or release its lock early.
        if pending_device is not None:
            self._pending_writes[pending_device] += 1
        task = asyncio.create_task(serialized())
        self._operations.add(task)
        task.add_done_callback(self._operations.discard)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            task.add_done_callback(self._report_abandoned_error)
            raise

    @staticmethod
    def _report_abandoned_error(task: asyncio.Task[Any]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            _LOGGER.error("Cloud backlog operation failed after caller cancellation: %s", error)

    def _db(self) -> sqlite3.Connection:
        if self._connection is None:
            raise RuntimeError("Cloud backlog database is not open")
        return self._connection

    def _open(self) -> tuple[set[str], dict[str, int]]:
        if self._connection is not None:
            return self._queued_devices.copy(), self._refresh_tokens.copy()
        connection = sqlite3.connect(self._path, check_same_thread=False)
        try:
            connection.execute("PRAGMA synchronous=FULL")
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS cloud_backlog (
                        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                        device_id TEXT NOT NULL,
                        frame BLOB NOT NULL,
                        frame_key BLOB NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        UNIQUE (device_id, frame_key)
                    )
                """)
                self._migrate_attempts(connection)
                connection.execute("""
                    CREATE INDEX IF NOT EXISTS cloud_backlog_device_sequence ON cloud_backlog (device_id, sequence)
                """)
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS cloud_replay_state (
                        device_id TEXT PRIMARY KEY,
                        batch_through INTEGER,
                        nack_streak INTEGER NOT NULL DEFAULT 0,
                        refresh_token INTEGER,
                        refresh_pending INTEGER NOT NULL DEFAULT 0
                    )
                """)
                devices = connection.execute("SELECT DISTINCT device_id FROM cloud_backlog")
                queued_devices = {device for (device,) in devices}
                refreshes = dict(connection.execute("""
                    SELECT device_id, refresh_token FROM cloud_replay_state WHERE refresh_pending = 1
                """))
        except sqlite3.Error:
            connection.close()
            raise
        self._connection = connection
        return queued_devices, refreshes

    @staticmethod
    def _migrate_attempts(connection: sqlite3.Connection) -> None:
        """Append durable bookkeeping without rebuilding legacy rows or indexes."""
        columns = connection.execute("PRAGMA table_info(cloud_backlog)").fetchall()
        if not any(column[1] == "attempts" for column in columns):
            connection.execute(
                "ALTER TABLE cloud_backlog ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0",
            )

    def _close(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    def _put(self, device_id: str, frame: bytes) -> None:
        connection = self._db()
        with connection:
            connection.execute("""
                INSERT INTO cloud_backlog (device_id, frame, frame_key)
                VALUES (?, ?, ?) ON CONFLICT (device_id, frame_key) DO NOTHING
            """, (device_id, frame, frame.rstrip(b"\r\n")))

    def _oldest(self, device_id: str) -> BacklogEntry | None:
        row = self._db().execute("""
            SELECT sequence, device_id, frame, attempts FROM cloud_backlog
            WHERE device_id = ? ORDER BY sequence LIMIT 1
        """, (device_id,)).fetchone()
        return BacklogEntry(*row) if row is not None else None

    def _reserve_attempt(self, device_id: str, sequence: int, limit: int) -> int | None:
        connection = self._db()
        with connection:
            updated = connection.execute("""
                UPDATE cloud_backlog SET attempts = attempts + 1
                WHERE device_id = ? AND sequence = ? AND attempts < ?
                  AND sequence = (SELECT MIN(sequence) FROM cloud_backlog WHERE device_id = ?)
            """, (device_id, sequence, limit, device_id)).rowcount
            if updated != 1:
                return None
            connection.execute("""
                INSERT INTO cloud_replay_state (device_id, batch_through)
                VALUES (?, (SELECT MAX(sequence) FROM cloud_backlog WHERE device_id = ?))
                ON CONFLICT (device_id) DO UPDATE SET batch_through = excluded.batch_through, nack_streak = 0
                WHERE cloud_replay_state.batch_through IS NULL OR cloud_replay_state.batch_through < ?
            """, (device_id, device_id, sequence))
            row = connection.execute(
                "SELECT attempts FROM cloud_backlog WHERE device_id = ? AND sequence = ?",
                (device_id, sequence),
            ).fetchone()
        return int(row[0])

    def _retire_head(
        self, device_id: str, sequence: int, nack_limit: int | None,
    ) -> tuple[NackOutcome, bool, int | None]:
        connection = self._db()
        with connection:
            deleted = connection.execute("""
                DELETE FROM cloud_backlog
                WHERE device_id = ? AND sequence = ?
                  AND sequence = (SELECT MIN(sequence) FROM cloud_backlog WHERE device_id = ?)
                  AND (? IS NULL OR (attempts > 0 AND sequence <= (
                    SELECT batch_through FROM cloud_replay_state WHERE device_id = ?
                  )))
            """, (device_id, sequence, device_id, nack_limit, device_id)).rowcount == 1
            abandoned = self._record_replay_outcome(connection, device_id, nack_limit) if deleted else None
            has_rows = connection.execute(
                "SELECT 1 FROM cloud_backlog WHERE device_id = ? LIMIT 1", (device_id,),
            ).fetchone() is not None
            token = self._read_refresh_token(connection, device_id)
        return NackOutcome(deleted, abandoned), has_rows, token

    @staticmethod
    def _record_replay_outcome(
        connection: sqlite3.Connection, device_id: str, nack_limit: int | None,
    ) -> int | None:
        if nack_limit is None:
            connection.execute("UPDATE cloud_replay_state SET nack_streak = 0 WHERE device_id = ?", (device_id,))
            return None
        batch_through, previous_streak = connection.execute("""
            SELECT batch_through, nack_streak FROM cloud_replay_state WHERE device_id = ?
        """, (device_id,)).fetchone()
        if previous_streak + 1 < nack_limit:
            connection.execute("""
                UPDATE cloud_replay_state SET nack_streak = nack_streak + 1 WHERE device_id = ?
            """, (device_id,))
            return None
        abandoned = connection.execute("""
            DELETE FROM cloud_backlog WHERE device_id = ? AND sequence <= ?
        """, (device_id, batch_through)).rowcount
        connection.execute("""
            UPDATE cloud_replay_state
            SET batch_through = NULL, nack_streak = 0, refresh_token = ?, refresh_pending = 1
            WHERE device_id = ?
        """, (batch_through, device_id))
        return abandoned

    @staticmethod
    def _read_refresh_token(connection: sqlite3.Connection, device_id: str) -> int | None:
        row = connection.execute("""
            SELECT refresh_token FROM cloud_replay_state WHERE device_id = ? AND refresh_pending = 1
        """, (device_id,)).fetchone()
        return row[0] if row is not None else None

    def _set_refresh_pending(self, device_id: str, token: int, pending: bool) -> tuple[bool, int | None]:
        connection = self._db()
        with connection:
            updated = connection.execute("""
                UPDATE cloud_replay_state SET refresh_pending = ?
                WHERE device_id = ? AND refresh_token = ? AND refresh_pending <> ?
            """, (pending, device_id, token, pending)).rowcount
            current_token = self._read_refresh_token(connection, device_id)
        return updated == 1, current_token
