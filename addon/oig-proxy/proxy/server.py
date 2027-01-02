#!/usr/bin/env python3
"""
TCP Proxy Server pro OIG Box ↔ Cloud.

Přijímá TCP spojení od OIG Boxu, forwarduje data do cloudu
a zpět. Paralelně parsuje XML framy a předává je do callbacku.

Supports ONLINE, HYBRID, and OFFLINE modes with local ACK generation.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from math import floor
from typing import Any

from typing import TYPE_CHECKING

try:
    from ..capture.frame_capture import FrameCapture
    from ..config import Config
    from ..parameter_refresh import (
        PARAMETER_READBACK_EVIDENCE_MAX_AGE_S, SA_READBACK_RESPONSE_S, ParameterReadbackRefresh,
    )
    from ..protocol.frame import FRAME_END, FRAME_START, MAX_FRAME_BYTES, extract_frame_from_buffer, infer_table_name
    from ..protocol.frames import build_end_time_frame, build_getactual_frame
    from ..protocol.parser import parse_mode_start, parse_parameter_change, parse_xml_frame, same_setting_value
    from ..protocol.ver_profile import (
        BOX_POLL_RESULTS, native_combined_setting_poll, native_frame_fields, native_receipt_fields,
    )
    from ..settings_constraints import (
        CONTROL_WRITE_WHITELIST, PHASE_CALIBRATION_CONTROLS, PowerControlLimits, validate_setting_value,
    )
    from ..twin.ack_parser import parse_tbl_events_ack
    from ..twin.delivery import TwinDelivery
    from .cloud_backlog import BacklogEntry, CloudBacklog
    from .combined_poll import PLAIN_CLOUD_END, CombinedPoll, SessionRenewal
    from .dns_resolve import DEFAULT_DNS_SERVER, is_listener_address, resolve_a_record, resolve_cloud_ipv4
    from .history_replay import (
        HISTORY_TABLES, HISTORY_TAGS, history_device, history_reply_issue, is_expired_history, upload_history,
    )
    from .live_measurement_ack import LiveMeasurementAck
    from .mode import ModeManager
    from .local_ack import build_local_ack
except ImportError:
    from capture.frame_capture import FrameCapture  # type: ignore[no-redef]
    from config import Config  # type: ignore[no-redef]
    from parameter_refresh import (  # type: ignore[no-redef]
        PARAMETER_READBACK_EVIDENCE_MAX_AGE_S, SA_READBACK_RESPONSE_S, ParameterReadbackRefresh,
    )
    from protocol.frame import (  # type: ignore[no-redef]
        FRAME_END, FRAME_START, MAX_FRAME_BYTES, extract_frame_from_buffer, infer_table_name,
    )
    from protocol.frames import build_end_time_frame, build_getactual_frame  # type: ignore[no-redef]
    from protocol.parser import (  # type: ignore[no-redef]
        parse_mode_start, parse_parameter_change, parse_xml_frame, same_setting_value,
    )
    from protocol.ver_profile import (  # type: ignore[no-redef]
        BOX_POLL_RESULTS, native_combined_setting_poll, native_frame_fields, native_receipt_fields,
    )
    from settings_constraints import (  # type: ignore[no-redef]
        CONTROL_WRITE_WHITELIST, PHASE_CALIBRATION_CONTROLS, PowerControlLimits, validate_setting_value,
    )
    from twin.ack_parser import parse_tbl_events_ack  # type: ignore[no-redef]
    from twin.delivery import TwinDelivery  # type: ignore[no-redef]
    from proxy.cloud_backlog import BacklogEntry, CloudBacklog  # type: ignore[no-redef]
    from proxy.combined_poll import PLAIN_CLOUD_END, CombinedPoll, SessionRenewal  # type: ignore[no-redef]
    from proxy.dns_resolve import (  # type: ignore[no-redef]
        DEFAULT_DNS_SERVER, is_listener_address, resolve_a_record, resolve_cloud_ipv4,
    )
    from proxy.history_replay import (  # type: ignore[no-redef]
        HISTORY_TABLES, HISTORY_TAGS, history_device, history_reply_issue, is_expired_history, upload_history,
    )
    from proxy.live_measurement_ack import LiveMeasurementAck  # type: ignore[no-redef]
    from proxy.mode import ModeManager  # type: ignore[no-redef]
    from proxy.local_ack import build_local_ack  # type: ignore[no-redef]

if TYPE_CHECKING:
    try:
        from ..telemetry.collector import TelemetryCollector
        from ..twin.state import TwinSetting
    except ImportError:
        from telemetry.collector import TelemetryCollector  # type: ignore[no-redef]
        from twin.state import TwinSetting  # type: ignore[no-redef]

logger = logging.getLogger(__name__)


TRACE_LEVEL = 5
CLOUD_DNS_RETRY_S = 10.0
CLOUD_DNS_TIMEOUT_S = 12.0
CLOUD_REPLAY_INTERVAL_S = 10.0
CLOUD_REPLAY_ATTEMPT_LIMIT = 2
CLOUD_REPLAY_BATCH_NACK_LIMIT = 3
_LIVE_MEASUREMENT_TABLES = HISTORY_TABLES | {"tbl_actual"}
TRANSPORT_RESULT_VALUES = frozenset({"ACK", "END"})
SETTING_POLL_TAGS = tuple(f"<Result>{result}</Result>".encode("ascii") for result in BOX_POLL_RESULTS)
# NOTE: kept in sync with sensor/processor.py:TRANSPORT_METADATA_KEYS. Not extracted
# to a shared module: the HAOS git-addon rebuild runs `git clean`, which deletes any
# new untracked file before the image is built.
TRANSPORT_METADATA_KEYS = frozenset(
    {
        "Confirm",
        "ID",
        "ID_Server",
        "NewValue",
        "Rdt",
        "Result",
        "TSec",
        "TblItem",
        "Tmr",
        "ToDo",
        "mytimediff",
    }
)

# Typ callbacku volaného při parsování frame
FrameCallback = Callable[[dict[str, Any]], Awaitable[None]]
ConfirmedSettingCallback = Callable[..., Awaitable[None]]
PhaseConfirmationCallback = Callable[[str, str, str, str, str], Awaitable[None]]

_PHASE_TABLE = "tbl_invertor_prm1"
_PHASE_KEYS = frozenset(key for _, key in PHASE_CALIBRATION_CONTROLS)
_PHASE_LIMITS = PowerControlLimits(phase_calibration_enabled=True)
_SA_TARGET = ("tbl_box_prms", "SA", 1)
_READBACK_KEYS = {
    table: keys - {"SA", "RQRESET"}
    for table, keys in CONTROL_WRITE_WHITELIST.items() if table.startswith("tbl_")
}


@dataclass
class _SentParameterRefresh:
    device_id: str
    clock_epoch: int
    source_stamp: float | None
    deadline: float
    accepted: bool = False
    has_parameters: bool = False


@dataclass(frozen=True)
class _BoxFrameObservation:
    fields: dict[str, str]
    actual_aliases: dict[tuple[str, str], str] | None = None


@dataclass
class _PhaseWrite:
    wire_identity: str | tuple[int, int]
    nonzero_baseline: tuple[int, float] | None = None
    receipt: tuple[int, float] | None = None
    pending_value: str | None = None
    expires_at: float = 0


@dataclass(frozen=True)
class _PhaseObservation:
    timing: tuple[int, float]
    value: str
    received_at: float


class _CloudProbe:
    """One recovery probe with distinct BOX and Cloud deadlines."""

    def __init__(self, first_frame_timeout: float, reply_timeout: float) -> None:
        self._loop = asyncio.get_running_loop()
        self.expiry: asyncio.Future[str] = self._loop.create_future()
        self._reply_timeout = reply_timeout
        self._awaiting_box = True
        self._timer = self._loop.call_later(first_frame_timeout, self.expiry.set_result, "box_first_frame_timeout")

    def note_box_frame(self) -> None:
        if self._awaiting_box and not self.expiry.done():
            self.stop_waiting()
            self._timer = self._loop.call_later(self._reply_timeout, self.expiry.set_result, "reply_timeout")

    def stop_waiting(self) -> None:
        self._awaiting_box = False
        self._timer.cancel()


class _OfflineFirstFrameTimeout(Exception):
    """A fallback connection supplied no complete BOX frame before its deadline."""


@dataclass
class _SessionTraffic:
    box_started: bool = False
    cloud_started: bool = False
    cloud_verified: bool = False
    probe: _CloudProbe | None = None
    live_ack: LiveMeasurementAck = field(default_factory=LiveMeasurementAck)
    upstream_started: bool = False
    combined_poll: CombinedPoll | None = None
    renewal: SessionRenewal | None = None
    connected_at: float = field(default_factory=time.monotonic)

    def note_box_read(self, data: bytes) -> None:
        if data:
            self.box_started = True
            self.renewal = None
        if self.combined_poll is not None:
            self.combined_poll.interrupt(data)

    @property
    def started(self) -> bool:
        return self.box_started or self.cloud_started


@dataclass(frozen=True)
class _BoxCloudFlow:
    cloud_writer: asyncio.StreamWriter
    session_id: str | None
    peer: str | None
    capture_id: int
    conn_id: int
    traffic: _SessionTraffic | None


@dataclass
class _CloudBoxFlow:
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    peer: str | None
    session_id: str | None
    conn_id: int
    traffic: _SessionTraffic | None
    buffer: bytearray = field(default_factory=bytearray)
    held_prefix: bytes = b""


@dataclass(frozen=True)
class _PollWriteHooks:
    before_write: Callable[[], None]
    guard: Callable[[], bool] | None = None


@dataclass(frozen=True)
class _PollReadback:
    offline: bool
    recovery_token: int | None
    admitted: TwinSetting | None


def _before_partial_marker(data: bytes, marker: bytes, start: int) -> int:
    for size in range(min(len(marker) - 1, len(data) - start), 0, -1):
        if data.endswith(marker[:size]):
            return len(data) - size
    return len(data)


def _box_frame_spans(data: bytes, oversized: bool) -> tuple[list[tuple[int, int]], int, bool]:
    """Find complete frames and the prefix ready to send, leaving only an unfinished tail."""
    frames: list[tuple[int, int]] = []
    cursor = 0
    if oversized:
        close = data.find(FRAME_END)
        if close < 0:
            return frames, _before_partial_marker(data, FRAME_END, cursor), True
        cursor = close + len(FRAME_END)

    while (start := data.find(FRAME_START, cursor)) >= 0:
        close = data.find(FRAME_END, start + len(FRAME_START))
        if close < 0:
            if len(data) - start < MAX_FRAME_BYTES:
                return frames, start, False
            return frames, _before_partial_marker(data, FRAME_END, start), True
        end = close + len(FRAME_END)
        cursor = end
        if end - start <= MAX_FRAME_BYTES:
            if data.startswith(b"\r\n", end):
                cursor += 2
            elif data.startswith((b"\r", b"\n"), end):
                cursor += 1
            frames.append((start, cursor))
    return frames, _before_partial_marker(data, FRAME_START, cursor), False


def _may_acknowledge_setting(frame: bytes) -> bool:
    return (b"<Result>ACK</Result>" in frame or b"<Result>NACK</Result>" in frame
            or b"<TblName>tbl_events</TblName>" in frame and b"<Type>Setting</Type>" in frame)


def _may_offer_setting_slot(frame: bytes) -> bool:
    return any(tag in frame for tag in SETTING_POLL_TAGS)


def _buffered_box_bytes(reader: asyncio.StreamReader) -> int:
    # StreamReader exposes no public count for bytes already received before a write.
    buffer = getattr(reader, "_buffer", None)
    return len(buffer) if isinstance(buffer, bytearray) else 0


def _pending_replacement_delimiter(frame: bytes) -> bytes:
    if frame.endswith(b"\n"):
        return b""
    return b"\n" if frame.endswith(b"\r") else b"\r\n"


class ProxyServer:
    """
    TCP proxy server.

    Přijímá spojení od Boxu na proxy_port.
    Pro každé spojení otevře spojení do cloudu.
    Forwarduje data oběma směry a parsuje framy z Boxu.
    """

    def __init__(
        self,
        config: Config,
        on_frame: FrameCallback | None = None,
        on_confirmed_setting: ConfirmedSettingCallback | None = None,
        twin_delivery: TwinDelivery | None = None,
        frame_capture: FrameCapture | None = None,
        telemetry_collector: "TelemetryCollector | None" = None,
        *,
        device_id_provider: Callable[[], str | None] | None = None,
        request_readback: Callable[[], TwinSetting | None] | None = None,
        on_phase_confirmation: PhaseConfirmationCallback | None = None,
    ) -> None:
        self.config = config
        self.on_frame = on_frame
        self.on_confirmed_setting = on_confirmed_setting
        self.on_phase_confirmation = on_phase_confirmation
        self.twin_delivery = twin_delivery
        self.frame_capture = frame_capture
        self.telemetry_collector = telemetry_collector
        self._device_id_provider = device_id_provider
        self._request_readback = request_readback
        self._on_sa_confirmed: Callable[[float], None] | None = None
        self._actual_readbacks: Callable[[str, dict[str, str]], dict[tuple[str, str], str]] | None = None
        self._sent_parameter_refresh: _SentParameterRefresh | None = None
        self._readback = ParameterReadbackRefresh()
        self._phase_writes: dict[tuple[str, str], _PhaseWrite] = {}
        self._phase_confirmations: dict[tuple[str, str], tuple[int, float]] = {}
        self._phase_observations: dict[tuple[str, str], _PhaseObservation] = {}
        self._server: asyncio.Server | None = None
        self._active_connections: set[asyncio.Task[None]] = set()
        self._box_peers: dict[str, str] = {}
        self._cloud_sessions: set[str] = set()
        self._hybrid_probe: str | None = None
        self._cloud_partial_sessions: set[str | None] = set()
        self._box_devices: dict[str, str | None] = {}
        self._offline_writers: set[asyncio.StreamWriter] = set()
        self._offline_reply_deadlines: dict[int, float] = {}
        self._combined_reply_writers: set[int] = set()
        self.mode_manager = ModeManager(config)
        self._cloud_backlog = self._make_cloud_backlog()
        self._archive_order = asyncio.Lock()
        self._archive_ready = asyncio.Event()
        self._replay_task: asyncio.Task[None] | None = None
        self._archive_refresh_ready: tuple[str, int, int] | None = None

        self._start_time: float = time.time()
        self.frames_received: int = 0
        self.frames_forwarded: int = 0
        self.cloud_connects: int = 0
        self.cloud_disconnects: int = 0
        self.cloud_timeouts: int = 0
        self.cloud_errors: int = 0
        self._active_connection_count: int = 0
        self._cloud_ip: str | None = None
        self._cloud_dns_lock = asyncio.Lock()
        self._cloud_dns_retry_at = 0.0

    def configure_parameter_readback(
        self, *, on_sa_confirmed: Callable[[float], None],
        actual_readbacks: Callable[[str, dict[str, str]], dict[tuple[str, str], str]] | None = None,
    ) -> None:
        """Connect the owner's readback evidence callbacks before listening for BOX traffic."""
        self._on_sa_confirmed = on_sa_confirmed
        self._actual_readbacks = actual_readbacks

    def _make_cloud_backlog(self) -> CloudBacklog | None:
        path = getattr(self.config, "cloud_backlog_path", None)
        return CloudBacklog(path) if path and self._device_id_provider is not None else None

    async def _open_cloud_backlog(self) -> None:
        if self._cloud_backlog is not None:
            try:
                await self._cloud_backlog.open()
            except (sqlite3.Error, OSError):
                logger.exception("Cloud history storage unavailable; offline history will receive no local ACK")

    def _listener_check(self) -> Callable[[str], bool]:
        """Snapshot the listener on the event loop before dispatching DNS work."""
        if self._server and self._server.sockets:
            host, port = self._server.sockets[0].getsockname()[:2]
        else:
            host, port = self.config.proxy_host, self.config.proxy_port
        same_port = port == self.config.cloud_port
        return lambda address: same_port and is_listener_address(address, host)

    async def _cloud_destination(self) -> str | None:
        """Share one checked IP and one retry window between live and history connections."""
        async with self._cloud_dns_lock:
            if self.mode_manager.force_offline_enabled() or time.monotonic() < self._cloud_dns_retry_at:
                return None
            try:
                points_to_self = self._listener_check()
                if self._cloud_ip and not points_to_self(self._cloud_ip):
                    return self._cloud_ip
                query = asyncio.to_thread(
                    resolve_cloud_ipv4, self.config.cloud_host,
                    getattr(self.config, "dns_upstream", DEFAULT_DNS_SERVER),
                    points_to_self, resolve_a_record,
                )
                self._cloud_ip = await asyncio.wait_for(query, timeout=CLOUD_DNS_TIMEOUT_S)
            except (OSError, ValueError) as exc:
                self._cloud_ip = None
                logger.warning("Cloud endpoint check failed: %s", exc)
            if self._cloud_ip is None:
                self._cloud_dns_retry_at = time.monotonic() + CLOUD_DNS_RETRY_S
                logger.warning("No usable Cloud address for %s, retry in %gs",
                               self.config.cloud_host, CLOUD_DNS_RETRY_S)
            if self.mode_manager.force_offline_enabled():
                return None
            return self._cloud_ip

    async def _open_cloud_connection(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        address = await self._cloud_destination()
        if address is None:
            raise OSError("Cloud DNS has no usable destination")
        return await asyncio.wait_for(
            asyncio.open_connection(address, self.config.cloud_port), timeout=self.config.cloud_connect_timeout,
        )

    async def start(self) -> None:
        """Spustí TCP server."""
        await self._open_cloud_backlog()
        self._server = await asyncio.start_server(
            self._handle_box_connection,
            self.config.proxy_host,
            self.config.proxy_port,
        )
        addr = self._server.sockets[0].getsockname() if self._server.sockets else "?"
        logger.info("🚀 OIG Proxy v2 naslouchá na %s:%s", *addr[:2])
        if not self.mode_manager.is_offline():
            await self._cloud_destination()
        self._start_cloud_replay()

    async def serve_forever(self) -> None:
        """Blokuje dokud není server zastaven."""
        if self._server is None:
            await self.start()
        server = self._server
        if server is None:
            return
        async with server:
            await server.serve_forever()

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        for task in list(self._active_connections):
            task.cancel()
        if self._active_connections:
            await asyncio.gather(*self._active_connections, return_exceptions=True)
        await self._close_cloud_backlog()
        if self.twin_delivery is not None:
            self.twin_delivery.shutdown()
        logger.info("OIG Proxy v2 zastavena")

    def is_box_connected(self) -> bool:
        return bool(self._box_peers)

    @property
    def box_peer(self) -> str | None:
        return next(reversed(self._box_peers.values()), None)

    async def apply_configured_mode(self, configured_mode: str) -> bool:
        """Apply the mode and reconnect idle offline BOX sockets to cloud."""
        if not await self.mode_manager.apply_configured_mode(configured_mode):
            return False
        await self._refresh_history_replay_mode()
        return True

    async def _refresh_history_replay_mode(self) -> None:
        if self.mode_manager.force_offline_enabled():
            await self._stop_cloud_replay()
        else:
            self._close_idle_offline_connections()
            self._start_cloud_replay()

    def _start_cloud_replay(self) -> None:
        backlog = self._cloud_backlog
        if (backlog is None or not backlog.available or self.mode_manager.force_offline_enabled()
                or self._replay_task is not None):
            return
        if backlog.pending:
            self._archive_ready.set()
        self._replay_task = asyncio.create_task(self._drain_cloud_backlog(backlog), name="cloud-history-replay")

    async def _stop_cloud_replay(self) -> None:
        task = self._replay_task
        if task is not None:
            self._replay_task = None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _close_cloud_backlog(self) -> None:
        await self._stop_cloud_replay()
        if self._cloud_backlog is not None:
            await self._cloud_backlog.close()

    async def _store_history(self, backlog: CloudBacklog, frame: bytes) -> bool:
        if not backlog.available:
            return False
        device = history_device(frame)
        expected = self._device_id_provider() if self._device_id_provider is not None else None
        if device is None or device != expected:
            logger.warning("Cloud history table rejected: invalid native frame or box identity")
            return False
        try:
            await backlog.put(device, frame)
        except (sqlite3.Error, OSError):
            logger.exception("Cloud history table could not be committed; BOX will receive no ACK")
            return False
        finally:
            # SQLite may finish a commit after cancellation of the BOX task.
            self._archive_ready.set()
        return True

    async def _drain_cloud_backlog(self, backlog: CloudBacklog) -> None:
        provider = self._device_id_provider
        if provider is None:
            return
        task = asyncio.current_task()
        loop = asyncio.get_running_loop()
        next_attempt = loop.time()
        # A reply can complete as cancellation reaches a socket await.
        while self._replay_task is task:
            await self._archive_ready.wait()
            await asyncio.sleep(max(0, next_attempt - loop.time()))
            expected = provider()
            if expected is not None and not backlog.pending_for(expected):
                self._archive_ready.clear()
                continue
            # During hybrid fallback, an acknowledged archive upload can also prove recovery.
            if expected is None or not self.mode_manager.should_try_cloud():
                next_attempt = loop.time() + CLOUD_REPLAY_INTERVAL_S
                continue
            try:
                await self._replay_oldest_history(backlog, expected)
            except (sqlite3.Error, OSError) as exc:
                logger.warning("Cloud history storage error: %s", type(exc).__name__)
            finally:
                next_attempt = loop.time() + CLOUD_REPLAY_INTERVAL_S

    async def _replay_oldest_history(self, backlog: CloudBacklog, expected: str) -> None:
        address = await self._cloud_destination()
        if address is None:
            return
        reservation = await self._reserve_history_attempt(backlog, expected)
        if reservation is None:
            return
        row, attempt = reservation
        try:
            reply = await upload_history(
                address, self.config.cloud_port, row.frame, self.config.cloud_connect_timeout,
            )
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
            failure: str | None = type(exc).__name__
        else:
            failure = history_reply_issue(reply)
        if failure is not None:
            await self._record_history_failure(backlog, row, attempt, failure)
            return
        await self._confirm_history_upload(backlog, row)

    async def _confirm_history_upload(self, backlog: CloudBacklog, row: BacklogEntry) -> None:
        if await backlog.acknowledge(row.device_id, row.sequence):
            table = infer_table_name(row.frame.decode("utf-8", errors="replace"))
            logger.info("Cloud ACK confirmed history item %s (%s)", row.sequence, table)
        if self._replay_task is not asyncio.current_task():
            return
        was_offline = self.mode_manager.is_offline()
        self.mode_manager.record_success()
        if was_offline:
            self._close_idle_offline_connections()

    async def _reserve_history_attempt(
        self, backlog: CloudBacklog, expected: str,
    ) -> tuple[BacklogEntry, int] | None:
        row = await self._oldest_unexpired_history(backlog, expected)
        if row is None:
            return None
        provider = self._device_id_provider
        if provider is None or row.device_id != provider():
            logger.warning("Cloud history item %s deferred: box identity not available", row.sequence)
            return None
        if row.attempts >= CLOUD_REPLAY_ATTEMPT_LIMIT:
            await self._record_history_failure(backlog, row, row.attempts, "attempt_limit_reached")
            return None
        attempt = await backlog.reserve_attempt(row.device_id, row.sequence, CLOUD_REPLAY_ATTEMPT_LIMIT)
        if attempt is None or row.device_id != provider():
            return None
        return row, attempt

    async def _oldest_unexpired_history(self, backlog: CloudBacklog, device_id: str) -> BacklogEntry | None:
        """Remove expired heads without using upload attempts or the inter-send delay."""
        now = time.time()
        while (row := await backlog.oldest(device_id)) is not None:
            if not is_expired_history(row.frame, now=now):
                return row
            if await backlog.discard(row.device_id, row.sequence):
                logger.info("Cloud history item %s expired before replay", row.sequence)
        return None

    @staticmethod
    async def _record_history_failure(
        backlog: CloudBacklog, row: BacklogEntry, attempt: int, reason: str,
    ) -> None:
        if attempt < CLOUD_REPLAY_ATTEMPT_LIMIT:
            logger.info("Cloud history item %s retained after attempt %s/%s: reason=%s",
                        row.sequence, attempt, CLOUD_REPLAY_ATTEMPT_LIMIT, reason)
            return
        discarded = await ProxyServer._discard_failed_replay(backlog, row, reason)
        if discarded:
            table = infer_table_name(row.frame.decode("utf-8", errors="replace"))
            logger.warning("Cloud history item %s (%s) discarded after %s attempts: reason=%s",
                           row.sequence, table, attempt, reason)

    @staticmethod
    async def _discard_failed_replay(backlog: CloudBacklog, row: BacklogEntry, reason: str) -> bool:
        if reason != "nack":
            return await backlog.discard(row.device_id, row.sequence)
        result = await backlog.discard_nack(row.device_id, row.sequence, CLOUD_REPLAY_BATCH_NACK_LIMIT)
        if result.abandoned_remaining is not None:
            logger.warning(
                "Cloud history batch abandoned for box %s after %s consecutive NACKs; discarded %s remaining items",
                row.device_id, CLOUD_REPLAY_BATCH_NACK_LIMIT, result.abandoned_remaining,
            )
        return result.removed

    def _close_idle_offline_connections(self) -> None:
        for writer in self._offline_writers:
            if id(writer) not in self._offline_reply_deadlines:
                writer.close()

    def is_cloud_connected(self) -> bool:
        return bool(self._cloud_sessions)

    def uptime_s(self) -> float:
        return time.time() - self._start_time

    def _record_telemetry_connection_end(
        self,
        *,
        box_connected_since_epoch: float | None,
        box_reason: str,
        box_peer: str | None,
        cloud_connected_since_epoch: float | None,
        cloud_reason: str,
    ) -> None:
        collector = self.telemetry_collector
        if collector is None:
            return
        collector.record_box_session_end(
            connected_since_epoch=box_connected_since_epoch,
            reason=box_reason,
            peer=box_peer,
        )
        if cloud_connected_since_epoch is not None:
            collector.record_cloud_session_end(
                connected_since_epoch=cloud_connected_since_epoch,
                reason=cloud_reason,
            )

    def _record_cloud_connect_failure(
        self,
        *,
        conn_id: int,
        failure_type: str,
        failure_detail: str,
        peer: str,
        will_go_offline: bool,
    ) -> None:
        collector = self.telemetry_collector
        if collector is None:
            return
        if failure_type == "timeout":
            collector.record_timeout(conn_id=conn_id)
        else:
            collector.record_response("", source="error", conn_id=conn_id)
        collector.record_error_context(
            event_type=f"error_cloud_connect_{failure_type}",
            details={
                "cloud_host": self.config.cloud_host,
                "cloud_port": self.config.cloud_port,
                "peer": peer,
                "error": failure_detail,
                "offline_fallback": will_go_offline,
            },
        )
        if will_go_offline:
            collector.record_offline_event(
                reason=f"cloud_connect_{failure_type}",
                local_ack=True,
                mode=str(self.mode_manager.runtime_mode.value),
            )

    def _local_getactual_interval_s(self) -> int:
        try:
            interval_s = int(getattr(self.config, "local_getactual_interval_s", 10))
        except (TypeError, ValueError):
            interval_s = 10
        return max(10, interval_s)

    def _start_local_getactual_task(
        self,
        box_writer: asyncio.StreamWriter,
        *,
        conn_id: int,
        peer: str | None,
    ) -> asyncio.Task[None] | None:
        if not bool(getattr(self.config, "local_getactual_enabled", False)):
            return None
        return asyncio.create_task(
            self._local_getactual_loop(box_writer, conn_id=conn_id, peer=peer),
            name=f"local-getactual-{conn_id}",
        )

    async def _stop_local_getactual_task(
        self,
        task: asyncio.Task[None] | None,
    ) -> None:
        if task is None or task.done():
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def _local_getactual_loop(
        self,
        box_writer: asyncio.StreamWriter,
        *,
        conn_id: int,
        peer: str | None,
    ) -> None:
        if not bool(getattr(self.config, "local_getactual_enabled", False)):
            return

        interval_s = self._local_getactual_interval_s()
        while not box_writer.is_closing():
            if self._getactual_paused(box_writer):
                await asyncio.sleep(interval_s)
                continue
            frame = build_getactual_frame()
            try:
                box_writer.write(frame)
                await box_writer.drain()
            except OSError as exc:
                logger.debug("Local GetActual stopped for %s: %s", peer or "unknown", exc)
                break

            self._capture_frame(frame, "proxy_to_box", conn_id=conn_id, peer=peer)
            if self.telemetry_collector is not None:
                self.telemetry_collector.record_frame_direction("proxy_to_box")
            logger.debug(
                "📤 Sent local GetActual to BOX peer=%s conn_id=%s interval=%ss",
                peer or "unknown",
                conn_id,
                interval_s,
            )
            await asyncio.sleep(interval_s)

    def _getactual_paused(self, writer: asyncio.StreamWriter) -> bool:
        return id(writer) in self._offline_reply_deadlines or id(writer) in self._combined_reply_writers

    def _claim_cloud_attempt(self, session_id: str) -> bool:
        if not self.mode_manager.should_try_cloud():
            return False
        if self.mode_manager.is_hybrid_mode() and self.mode_manager.is_offline():
            if self._hybrid_probe is not None:
                return False
            self._hybrid_probe = session_id
        return True

    def _release_cloud_probe(self, session_id: str | None) -> None:
        if self._hybrid_probe == session_id:
            self._hybrid_probe = None

    def _cloud_skip_reason(self) -> str:
        if self.mode_manager.force_offline_enabled():
            return "configured_offline_mode"
        if self._hybrid_probe is not None:
            return "hybrid_probe_pending"
        return "hybrid_retry_cooldown"

    def _cloud_failure_superseded(self, traffic: _SessionTraffic, epoch: int) -> bool:
        """A recovered Cloud supersedes a pending probe or a previous epoch's untouched socket."""
        if self.mode_manager.is_offline():
            return False
        if traffic.probe is not None:
            return True
        return (self.mode_manager.is_hybrid_mode() and not traffic.started
                and epoch != self.mode_manager.cloud_epoch)

    def _record_unverified_cloud_end(self, reason: str, started: bool) -> str:
        phase = "before_valid_reply" if started else "before_exchange"
        detail = f"{reason}_{phase}"
        if reason == "box_first_frame_timeout":
            # No complete BOX request reached Cloud. Keep the next recovery attempt eligible.
            return detail
        if reason == "reply_timeout":
            self.cloud_timeouts += 1
        else:
            self.cloud_errors += 1
        self.mode_manager.record_failure(reason=detail)
        return detail

    def _record_cloud_connect_error(
        self, exc: OSError, conn_id: int, peer: str, session_id: str,
    ) -> tuple[str, bool]:
        failure_type = "timeout" if isinstance(exc, TimeoutError) else "oserror"
        if failure_type == "timeout":
            self.cloud_timeouts += 1
        else:
            self.cloud_errors += 1
        logger.error("Cloud connect failed (%s): %s (session=%s)", failure_type, exc, session_id)
        self.mode_manager.record_failure(reason=str(exc))
        fallback = self.mode_manager.is_hybrid_mode() or self.mode_manager.is_offline()
        self._record_cloud_connect_failure(
            conn_id=conn_id,
            failure_type=failure_type,
            failure_detail=str(exc),
            peer=peer,
            will_go_offline=fallback,
        )
        return failure_type, fallback

    async def _handle_box_connection(
        self,
        box_reader: asyncio.StreamReader,
        box_writer: asyncio.StreamWriter,
    ) -> None:
        """Handler pro nové připojení od Boxu.

        Generates unique session ID for tracking twin delivery per TCP session.
        Cloud-initiated settings take priority over local queue.
        """
        current = asyncio.current_task()
        if current is not None:
            self._active_connections.add(current)
        session_conn_id = id(current)

        peer = box_writer.get_extra_info("peername", ("?", "?"))
        peer_str = f"{peer[0]}:{peer[1]}"

        # Reject excess connections immediately to prevent reconnect storm / FD exhaustion
        if self._active_connection_count >= self.config.max_concurrent_connections:
            logger.warning(
                "⚠️ Max concurrent connections (%d) reached, rejecting %s:%s",
                self.config.max_concurrent_connections,
                *peer[:2],
            )
            box_writer.close()
            try:
                await box_writer.wait_closed()
            except Exception as exc:  # noqa: BLE001
                logger.debug("wait_closed error during rejection: %s", exc)
            if current is not None:
                self._active_connections.discard(current)
            return
        self._active_connection_count += 1

        import uuid
        session_id = str(uuid.uuid4())

        self._box_peers[session_id] = peer_str
        box_connected_since_epoch = time.time()
        cloud_connected_since_epoch: float | None = None
        cloud_disconnect_reason = "not_connected"
        box_disconnect_reason = "eof"
        cloud_writer: asyncio.StreamWriter | None = None
        local_getactual_task: asyncio.Task[None] | None = None
        logger.info("📦 BOX připojen z %s:%s (session=%s)", *peer[:2], session_id)

        try:
            if self._claim_cloud_attempt(session_id):
                cloud_epoch = self.mode_manager.cloud_epoch
                try:
                    cloud_reader, cloud_writer = await self._open_cloud_connection()
                except OSError as exc:
                    failure_type, fallback = self._record_cloud_connect_error(
                        exc, session_conn_id, peer_str, session_id,
                    )
                    box_disconnect_reason = f"cloud_connect_{failure_type}"
                    if not fallback:
                        return
                    box_disconnect_reason = f"offline_fallback_{failure_type}"
                else:
                    if cloud_reader is None or cloud_writer is None:
                        box_disconnect_reason = "cloud_connect_missing_stream"
                        return
                    logger.info(
                        "☁️ Cloud spojen: %s:%s (session=%s)",
                        self.config.cloud_host, self.config.cloud_port, session_id,
                    )
                    self.cloud_connects += 1
                    self._cloud_sessions.add(session_id)
                    cloud_connected_since_epoch = time.time()
                    cloud_disconnect_reason = "box_closed"
                    local_getactual_task = self._start_local_getactual_task(
                        box_writer, conn_id=session_conn_id, peer=peer_str,
                    )
                    traffic = _SessionTraffic()
                    reply_timeout = (
                        self.config.cloud_ack_timeout if self._hybrid_probe == session_id else None
                    )
                    cloud_reason = await self._run_cloud_pipes(
                        box_reader, box_writer, cloud_reader, cloud_writer, peer, session_id,
                        session_conn_id, traffic, reply_timeout,
                    )
                    if cloud_reason is None:
                        return

                    cloud_disconnect_reason = cloud_reason
                    box_disconnect_reason = f"cloud_{cloud_reason}"
                    fallback_candidate = cloud_reason in {
                        "eof", "read_error", "box_first_frame_timeout", "reply_timeout",
                    }
                    if (fallback_candidate and not traffic.cloud_verified
                            and self._cloud_failure_superseded(traffic, cloud_epoch)):
                        return
                    if (fallback_candidate and not traffic.cloud_verified
                            and (not traffic.started or self.mode_manager.is_hybrid_mode())):
                        cloud_disconnect_reason = self._record_unverified_cloud_end(
                            cloud_reason, traffic.started,
                        )
                    elif cloud_reason == "read_error":
                        self.cloud_errors += 1

                    if (not fallback_candidate or traffic.started or box_writer.is_closing()
                            or not self.mode_manager.is_hybrid_mode()):
                        return
                    box_disconnect_reason = f"offline_fallback_{cloud_disconnect_reason}"
                    logger.info(
                        "Cloud disconnected before relaying data; handling BOX locally "
                        "(session=%s, reason=%s, failures=%d)",
                        session_id, cloud_disconnect_reason, self.mode_manager.fail_count,
                    )
                    cloud_writer.close()
                    self._cloud_sessions.discard(session_id)
                    self.cloud_disconnects += 1
                    if self.telemetry_collector is not None:
                        self.telemetry_collector.record_cloud_session_end(
                            connected_since_epoch=cloud_connected_since_epoch,
                            reason=cloud_disconnect_reason,
                        )
                    cloud_connected_since_epoch = None
            else:
                logger.info("☁️ Skipping cloud connection (mode=%s)", self.mode_manager.configured_mode)
                box_disconnect_reason = "offline_mode"
                if self.telemetry_collector is not None:
                    self.telemetry_collector.record_offline_event(
                        reason=self._cloud_skip_reason(),
                        local_ack=True,
                        mode=str(self.mode_manager.runtime_mode.value),
                    )

            self._release_cloud_probe(session_id)
            self._offline_writers.add(box_writer)
            if local_getactual_task is None:
                local_getactual_task = self._start_local_getactual_task(
                    box_writer, conn_id=session_conn_id, peer=peer_str,
                )
            local_reason = await self._pipe_box_offline(box_reader, box_writer, peer, session_id=session_id)
            box_disconnect_reason = local_reason or box_disconnect_reason
        finally:
            self._release_cloud_probe(session_id)
            self._offline_writers.discard(box_writer)
            await self._stop_local_getactual_task(local_getactual_task)
            if self.twin_delivery is not None:
                self.twin_delivery.clear_session(session_id)
            self._box_devices.pop(session_id, None)
            self._cloud_partial_sessions.discard(session_id)
            if self.telemetry_collector is not None:
                self.telemetry_collector.discard_requests(session_conn_id)
            for writer in (box_writer, cloud_writer):
                if writer is not None and not writer.is_closing():
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except OSError as exc:
                        logger.debug("wait_closed error in pipe cleanup: %s", exc)
            self._record_telemetry_connection_end(
                box_connected_since_epoch=box_connected_since_epoch,
                box_reason=box_disconnect_reason,
                box_peer=peer_str,
                cloud_connected_since_epoch=cloud_connected_since_epoch,
                cloud_reason=cloud_disconnect_reason,
            )
            self._active_connection_count -= 1
            self._box_peers.pop(session_id, None)
            self._cloud_sessions.discard(session_id)
            if cloud_connected_since_epoch is not None:
                self.cloud_disconnects += 1
            if current is not None:
                self._active_connections.discard(current)
            logger.info(
                "🔌 BOX odpojen: %s:%s (session=%s) reason=%s cloud_reason=%s",
                *peer[:2], session_id, box_disconnect_reason, cloud_disconnect_reason,
            )

    async def _run_cloud_pipes(
        self,
        box_reader: asyncio.StreamReader, box_writer: asyncio.StreamWriter,
        cloud_reader: asyncio.StreamReader, cloud_writer: asyncio.StreamWriter,
        peer: tuple, session_id: str, conn_id: int, traffic: _SessionTraffic,
        reply_timeout: float | None,
    ) -> str | None:
        """Return the Cloud closure reason if the Cloud pipe ended first."""
        if reply_timeout is not None:
            traffic.probe = _CloudProbe(self.config.hybrid_box_first_frame_timeout, reply_timeout)
        box_pipe = asyncio.create_task(self._pipe_box_to_cloud(
            box_reader, cloud_writer, box_writer, peer=peer, session_id=session_id, conn_id=conn_id,
            traffic=traffic,
        ))
        cloud_pipe = asyncio.create_task(self._pipe_cloud_to_box(
            cloud_reader, box_writer, peer=peer, session_id=session_id, conn_id=conn_id,
            traffic=traffic,
        ))
        return await self._wait_cloud_pipes(box_pipe, cloud_pipe, traffic.probe)

    @staticmethod
    async def _wait_cloud_pipes(
        box_pipe: asyncio.Task[str], cloud_pipe: asyncio.Task[str], probe: _CloudProbe | None,
    ) -> str | None:
        """Stop both directions after the first pipe or recovery deadline ends."""
        pending: set[asyncio.Future[str]] = {box_pipe, cloud_pipe}
        if probe is not None:
            pending.add(probe.expiry)
        try:
            done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if probe is not None:
                probe.stop_waiting()
            for task in (box_pipe, cloud_pipe):
                if not task.done():
                    task.cancel()
            await asyncio.gather(box_pipe, cloud_pipe, return_exceptions=True)
        if probe is not None and probe.expiry in done:
            return probe.expiry.result()
        if box_pipe in done:
            return "write_error" if box_pipe.result() == "cloud_write_error" else None
        return cloud_pipe.result()

    async def _pipe_box_to_cloud(
        self,
        box_reader: asyncio.StreamReader,
        cloud_writer: asyncio.StreamWriter,
        box_writer: asyncio.StreamWriter | None = None,
        peer: tuple | None = None,
        session_id: str | None = None,
        *,
        conn_id: int | None = None,
        traffic: _SessionTraffic | None = None,
    ) -> str:
        """Forward original bytes, substituting at most one eligible poll in a read."""
        peer_str = f"{peer[0]}:{peer[1]}" if peer and len(peer) >= 2 else None
        pipe_id = id(asyncio.current_task())
        if conn_id is None:
            conn_id = pipe_id
        flow = _BoxCloudFlow(cloud_writer, session_id, peer_str, pipe_id, conn_id, traffic)
        tail = b""
        prewire_end = 0
        oversized = False
        dropped_delimiter = b""

        def record_local_write() -> None:
            nonlocal prewire_end
            prewire_end = len(data) + _buffered_box_bytes(box_reader)

        while True:
            incoming, eof = await self._read_box_for_cloud(box_reader, cloud_writer, tail)

            if traffic is not None:
                traffic.note_box_read(incoming)
            received_at = time.monotonic()
            # The optional line ending belongs to the previous replaced frame, even
            # when either delimiter byte arrives in a later read.
            received_size = len(incoming)
            if dropped_delimiter == b"\r\n" and incoming.startswith(b"\r"):
                incoming = incoming[1:]
                dropped_delimiter = b"\n"
            if dropped_delimiter and incoming:
                incoming = incoming.removeprefix(b"\n")
                dropped_delimiter = b""
            prewire_end = max(0, prewire_end - (received_size - len(incoming)))
            data = tail + incoming
            spans, ready, oversized = _box_frame_spans(data, oversized)
            tail = data[ready:]
            if eof:
                ready = len(data)
            frames = [data[start:end] for start, end in spans]
            poll_candidates = [_may_offer_setting_slot(frame) for frame in frames]
            ambiguous = sum(poll_candidates) > 1
            last_reply_start = max((start for frame, (start, _) in zip(frames, spans)
                                    if _may_acknowledge_setting(frame)), default=-1)
            send_from = 0
            local_write_failed = False
            forwarded_frames: list[bytes] = []
            readback_fields: list[_BoxFrameObservation] = []
            for frame, (start, end), poll_candidate in zip(frames, spans, poll_candidates):
                is_poll = box_writer is not None and poll_candidate
                is_archive = self._cloud_backlog is not None and box_writer is not None and any(
                    tag in frame for tag in HISTORY_TAGS
                )
                flush_before = self._flush_before_box_frame(frame, is_archive, is_poll, ambiguous, traffic)
                if flush_before and send_from < start:
                    if not await self._forward_box_bytes(
                        data[send_from:start], forwarded_frames, readback_fields, flow,
                    ):
                        return "cloud_write_error"
                    send_from = start
                    forwarded_frames.clear()
                    readback_fields.clear()
                if is_archive:
                    failure = await self._forward_history_frame(
                        frame, flow,
                        allow_local_receipt=start >= prewire_end, received_at=received_at,
                    )
                    if failure is not None:
                        return failure
                    send_from = end
                    continue
                observed, consumed = await self._observe_box_stream_frame(
                    frame, flow, allow_local_receipt=start >= prewire_end, received_at=received_at,
                )
                if consumed:
                    send_from = end
                    if end == len(data):
                        dropped_delimiter = _pending_replacement_delimiter(frame)
                    continue
                if box_writer is not None and is_poll:
                    replaced, failed = await self._dispatch_box_poll(
                        frame, data, box_writer, box_reader, flow, ambiguous,
                        bool(tail) or start < last_reply_start, record_local_write,
                    )
                    local_write_failed = local_write_failed or failed
                    if replaced:
                        send_from = end
                        if end == len(data):
                            dropped_delimiter = _pending_replacement_delimiter(frame)
                        continue
                forwarded_frames.append(frame)
                if observed is not None and observed.fields.get("TblName") != "tbl_events":
                    readback_fields.append(observed)
            prewire_end = max(0, prewire_end - ready)
            if not await self._forward_box_bytes(
                data[send_from:len(data) if local_write_failed else ready],
                forwarded_frames, readback_fields, flow,
            ):
                return "cloud_write_error"
            if local_write_failed:
                return "box_write_error"
            if eof:
                self._write_eof(cloud_writer)
                return "box_closed"

    @staticmethod
    def _flush_before_box_frame(
        frame: bytes, archive: bool, poll: bool, ambiguous: bool, traffic: _SessionTraffic | None,
    ) -> bool:
        if archive or poll and not ambiguous:
            return True
        combined = traffic.combined_poll if traffic is not None else None
        return combined is not None and combined.active and _may_acknowledge_setting(frame)

    async def _dispatch_box_poll(
        self, frame: bytes, data: bytes, box_writer: asyncio.StreamWriter, box_reader: asyncio.StreamReader,
        flow: _BoxCloudFlow, ambiguous: bool, buffered_reply: bool, before_write: Callable[[], None],
    ) -> tuple[bool, bool]:
        if self._offer_combined_poll(frame, data, box_reader, flow):
            return False, False
        try:
            replaced = await self._deliver_pending_for_poll(
                frame, box_writer, flow.session_id, conn_id=flow.capture_id, peer=flow.peer,
                transport_block=self._box_poll_blocker(ambiguous, flow.traffic),
                buffered_reply=buffered_reply or bool(_buffered_box_bytes(box_reader)),
                hooks=_PollWriteHooks(before_write),
            )
        except OSError:
            # The BOX may have received the Setting. Keep this poll owned and forward its neighbors.
            return True, True
        self._consider_session_renewal(frame, data, box_reader, flow, replaced)
        return replaced, False

    def _consider_session_renewal(
        self, frame: bytes, data: bytes, reader: asyncio.StreamReader, flow: _BoxCloudFlow, replaced: bool,
    ) -> None:
        traffic = flow.traffic
        if (replaced or traffic is None or traffic.combined_poll is not None
                or not traffic.live_ack.at_reply_boundary or b"<Result>IsNewSet</Result>" not in frame
                or not data.endswith(b"\r\n") or data.rstrip(b"\r\n") != frame.rstrip(b"\r\n")
                or _buffered_box_bytes(reader) or reader.at_eof()):
            return
        delivery = self.twin_delivery
        session_id = flow.session_id
        device_id = self._bound_box_device(session_id)
        if (delivery is not None and session_id is not None and device_id is not None
                and self._can_renew_session(delivery, device_id, session_id)
                and delivery.valid_local_poll(frame, device_id)):
            traffic.renewal = SessionRenewal(reader)

    def _can_renew_session(self, delivery: TwinDelivery, device_id: str, session_id: str) -> bool:
        return (not self.mode_manager.is_offline() and session_id != self._hybrid_probe
                and not getattr(self.config, "local_getactual_enabled", False)
                and session_id not in self._cloud_partial_sessions
                and delivery.can_renew_local_session(device_id, session_id))

    def _offer_combined_poll(
        self, frame: bytes, data: bytes, box_reader: asyncio.StreamReader, flow: _BoxCloudFlow,
    ) -> bool:
        """A combined frame always goes upstream. Only its first isolated dialogue can open a slot."""
        fields = native_combined_setting_poll(frame)
        if fields is None:
            return False
        traffic = flow.traffic
        delivery = self.twin_delivery
        device = self._bound_box_device(flow.session_id)
        if (traffic is not None and not traffic.cloud_started and not traffic.upstream_started
                and delivery is not None and device == fields["ID_Device"]
                and not self.mode_manager.is_offline() and not _buffered_box_bytes(box_reader)
                and data.rstrip(b"\r\n") == frame.rstrip(b"\r\n")):
            traffic.combined_poll = CombinedPoll(frame, box_reader)
        return True

    @staticmethod
    def _box_poll_blocker(ambiguous: bool, traffic: _SessionTraffic | None) -> str | None:
        if ambiguous:
            return "ambiguous_box_batch"
        if (traffic is not None and traffic.combined_poll is not None
                and not traffic.combined_poll.released.is_set()):
            return "combined_cloud_pending"
        return None

    @staticmethod
    async def _read_box_for_cloud(
        box_reader: asyncio.StreamReader, cloud_writer: asyncio.StreamWriter, tail: bytes,
    ) -> tuple[bytes, bool]:
        try:
            # Use the bytes already available without imposing a frame boundary.
            incoming = await box_reader.read(sys.maxsize)
            return incoming, not incoming
        except asyncio.CancelledError:
            # Cloud may half-close while it can still read the withheld BOX tail.
            if tail and not cloud_writer.is_closing():
                try:
                    cloud_writer.write(tail)
                except OSError:
                    pass
            raise
        except asyncio.IncompleteReadError as exc:
            return exc.partial, True
        except OSError:
            return b"", True

    async def _forward_history_frame(
        self, frame: bytes, flow: _BoxCloudFlow,
        *, allow_local_receipt: bool, received_at: float,
    ) -> str | None:
        """Forward current history on its Cloud connection before local observation."""
        if not self._write_box_bytes(
            frame, [frame], flow.cloud_writer, flow.session_id, flow.conn_id, flow.traffic,
        ):
            return "cloud_write_error"
        observed, _ = await self._observe_box_stream_frame(
            frame, flow, allow_local_receipt=allow_local_receipt, received_at=received_at,
        )
        if not await self._drain_box_bytes(
            flow.cloud_writer, flow.session_id, [frame], [observed] if observed is not None else [],
        ):
            return "cloud_write_error"
        return None

    async def _forward_box_bytes(
        self, data: bytes, frames: list[bytes], observed: list[_BoxFrameObservation],
        flow: _BoxCloudFlow,
    ) -> bool:
        if not data:
            return True
        if not self._write_box_bytes(data, frames, flow.cloud_writer, flow.session_id, flow.conn_id, flow.traffic):
            return False
        return await self._drain_box_bytes(flow.cloud_writer, flow.session_id, frames, observed)

    def _write_box_bytes(
        self, data: bytes, frames: list[bytes], cloud_writer: asyncio.StreamWriter,
        session_id: str | None, conn_id: int, traffic: _SessionTraffic | None,
    ) -> bool:
        delivery = self.twin_delivery
        try:
            self._record_cloud_requests(frames, conn_id)
            cloud_writer.write(data)
            self._mark_upstream_started(traffic, data)
            self._note_recovery_measurements(traffic, session_id, data, frames)
            if frames and traffic is not None and traffic.probe is not None:
                # A reply may already arrive while the upstream drain yields.
                traffic.probe.note_box_frame()
            forwarded = data.strip(b"\r\n")
            if delivery is not None and self._bound_box_device(session_id) is not None and forwarded:
                poll = frames[0] if (len(frames) == 1 and session_id not in self._cloud_partial_sessions
                                     and not cloud_writer.is_closing()
                                     and forwarded == frames[0].rstrip(b"\r\n")) else None
                # The response can arrive while drain yields to the Cloud pipe.
                delivery.note_forwarded_clock_poll(poll, session_id)
        except OSError as exc:
            self._note_cloud_write_error(session_id, exc)
            return False
        return True

    @staticmethod
    def _mark_upstream_started(traffic: _SessionTraffic | None, data: bytes) -> None:
        if traffic is not None and data.strip(b"\r\n"):
            traffic.upstream_started = True

    def _note_recovery_measurements(
        self, traffic: _SessionTraffic | None, session_id: str | None, data: bytes, frames: list[bytes],
    ) -> None:
        if traffic is not None and data.strip(b"\r\n"):
            candidate = self._recovery_measurement_candidate(session_id, data, frames)
            traffic.live_ack.note_forwarded(frames or [data], candidate)

    def _recovery_measurement_candidate(
        self, session_id: str | None, data: bytes, frames: list[bytes],
    ) -> Callable[[bytes], tuple[str, int, int] | None] | None:
        backlog = self._cloud_backlog
        if backlog is None or self._request_readback is None:
            return None
        device_id = self._recovery_flow_device(session_id)
        token = backlog.recovery_refresh_token(device_id) if device_id is not None else None
        if (device_id is not None and token is not None and len(frames) == 1
                and data.strip(b"\r\n") == frames[0].rstrip(b"\r\n")):
            return partial(self._recovery_measurement, device_id, token, self.mode_manager.cloud_epoch)
        return None

    def _recovery_flow_device(self, session_id: str | None) -> str | None:
        if session_id is None or self._device_id_provider is None:
            return None
        if session_id in self._box_devices:
            return self._bound_box_device(session_id)
        return self._device_id_provider()

    def _recovery_measurement(
        self, device_id: str, token: int, epoch: int, frame: bytes,
    ) -> tuple[str, int, int] | None:
        fields = native_frame_fields(frame)
        delivery = self.twin_delivery
        if (delivery is None or fields is None or fields.get("TblName") not in _LIVE_MEASUREMENT_TABLES
                or fields.get("ID_Device") != device_id or fields.get("ID_SubD", "0") != "0"
                or fields.get("Reason") != "Table" or "Result" in fields or "TblItem" in fields):
            return None
        _, stamp = delivery.box_readback_time(device_id, fields.get("DT", ""))
        return (device_id, token, epoch) if stamp is not None else None

    async def _drain_box_bytes(
        self, cloud_writer: asyncio.StreamWriter, session_id: str | None,
        frames: list[bytes], observed: list[_BoxFrameObservation],
    ) -> bool:
        try:
            await cloud_writer.drain()
        except OSError as exc:
            self._note_cloud_write_error(session_id, exc)
            return False
        self.frames_forwarded += len(frames)
        for frame in observed:
            self._observe_parameter_readback(frame, session_id)
        return True

    def _note_cloud_write_error(self, session_id: str | None, exc: OSError) -> None:
        if self.twin_delivery is not None:
            self.twin_delivery.note_forwarded_clock_poll(None, session_id)
        self.cloud_errors += 1
        self.mode_manager.record_failure(reason="cloud_write_error")
        logger.info("Cloud write failed after BOX traffic: %s (session=%s)", exc, session_id)

    async def _observe_box_stream_frame(
        self, frame: bytes, flow: _BoxCloudFlow,
        *, allow_local_receipt: bool, received_at: float,
    ) -> tuple[_BoxFrameObservation | None, bool]:
        self._capture_frame(frame, "box_to_cloud", conn_id=flow.capture_id, peer=flow.peer)
        observed = await self._process_frame(frame)
        result = await self._handle_twin_frames(
            frame, flow.session_id, allow_local_receipt=allow_local_receipt, received_at=received_at,
        )
        if observed is not None and observed.fields.get("TblName") == "tbl_events":
            self._observe_parameter_readback(observed, flow.session_id)
        if self.telemetry_collector is not None:
            self.telemetry_collector.record_frame_direction("box_to_proxy")
        return observed, await self._consume_combined_receipt(flow, result, observed)

    async def _consume_combined_receipt(
        self, flow: _BoxCloudFlow, result: str | None, observed: _BoxFrameObservation | None,
    ) -> bool:
        poll = flow.traffic.combined_poll if flow.traffic is not None else None
        if poll is None or not await poll.consume(result):
            return False
        if observed is not None:
            self._observe_parameter_readback(observed, flow.session_id)
        return True

    def _record_cloud_requests(self, frames: list[bytes], conn_id: int) -> None:
        collector = self.telemetry_collector
        if collector is None:
            return
        for frame in frames:
            text = frame.decode("utf-8", errors="replace")
            table = self._effective_table_name(parse_xml_frame(text), text)
            collector.record_request(table or None, conn_id)

    @staticmethod
    def _write_eof(writer: asyncio.StreamWriter) -> None:
        """Forward a peer half-close when the transport supports it."""
        try:
            can_write_eof = getattr(writer, "can_write_eof", None)
            if callable(can_write_eof) and can_write_eof():
                writer.write_eof()
        except OSError as exc:
            logger.debug("EOF forwarding failed: %s", type(exc).__name__)

    async def _pipe_cloud_to_box(
        self,
        cloud_reader: asyncio.StreamReader,
        box_writer: asyncio.StreamWriter,
        peer: tuple | None = None,
        session_id: str | None = None,
        *,
        conn_id: int | None = None,
        traffic: _SessionTraffic | None = None,
    ) -> str:
        """Forward Cloud bytes and reserve only a qualified combined-poll terminal reply."""
        peer_str = f"{peer[0]}:{peer[1]}" if peer and len(peer) >= 2 else None
        if conn_id is None:
            conn_id = id(asyncio.current_task())
        flow = _CloudBoxFlow(cloud_reader, box_writer, peer_str, session_id, conn_id, traffic)
        while True:
            try:
                data = await cloud_reader.read(4096)
            except (asyncio.IncompleteReadError, OSError) as exc:
                self._log_cloud_read_failure(flow, exc)
                return "read_error"
            try:
                terminal = await self._relay_cloud_read(data, flow)
            except OSError:
                return "box_write_error"
            if terminal is not None:
                return terminal

    def _log_cloud_read_failure(self, flow: _CloudBoxFlow, exc: Exception) -> None:
        traffic = flow.traffic
        if traffic is not None and not traffic.cloud_verified and self.mode_manager.is_hybrid_mode():
            logger.info(
                "Hybrid upstream read failed error=%s errno=%s elapsed_ms=%.1f "
                "box_started=%s cloud_started=%s session=%s",
                type(exc).__name__, getattr(exc, "errno", None),
                (time.monotonic() - traffic.connected_at) * 1000,
                traffic.box_started, traffic.cloud_started, flow.session_id,
            )

    async def _relay_cloud_read(self, data: bytes, flow: _CloudBoxFlow) -> str | None:
        traffic = flow.traffic
        if not data:
            if flow.held_prefix:
                flow.writer.write(flow.held_prefix)
                await flow.writer.drain()
            # The handler can still reuse an untouched BOX socket.
            if traffic is None or traffic.started:
                self._write_eof(flow.writer)
            return "eof"
        data = flow.held_prefix + data
        flow.held_prefix = b""
        if traffic is not None:
            traffic.cloud_started = True
        if self._waits_for_plain_end(data, traffic):
            flow.held_prefix = data
            return None
        combined = self._combined_end_candidate(data, flow.buffer, traffic)
        if combined is not None:
            return await self._relay_combined_end(data, flow, combined)
        if traffic is not None:
            traffic.combined_poll = None
        return await self._relay_cloud_before_renewal(data, flow)

    async def _relay_cloud_before_renewal(self, data: bytes, flow: _CloudBoxFlow) -> str | None:
        traffic = flow.traffic
        renewal = traffic.renewal if traffic is not None else None
        reply = renewal.observe_reply(data) if renewal is not None else False
        await self._relay_unmodified_cloud(data, flow)
        if traffic is None or renewal is None or traffic.renewal is not renewal or reply is False:
            return None
        traffic.renewal = None
        if reply is True and self._renewal_exchange_settled(flow, renewal, traffic):
            logger.info("Renewing BOX connection after terminal local setting timeout (session=%s)", flow.session_id)
            return "local_setting_session_renewal"
        return None

    def _renewal_exchange_settled(
        self, flow: _CloudBoxFlow, renewal: SessionRenewal, traffic: _SessionTraffic,
    ) -> bool:
        if (flow.buffer or not traffic.live_ack.at_reply_boundary or flow.writer.is_closing()
                or renewal.reader.at_eof() or _buffered_box_bytes(renewal.reader)
                or _buffered_box_bytes(flow.reader)):
            return False
        delivery = self.twin_delivery
        session_id = flow.session_id
        device_id = self._bound_box_device(session_id)
        if delivery is None or session_id is None or device_id is None:
            return False
        delivery.poll_timeouts()
        return self._can_renew_session(delivery, device_id, session_id)

    async def _relay_combined_end(
        self, data: bytes, flow: _CloudBoxFlow, combined: CombinedPoll,
    ) -> str | None:
        verified = self._observe_cloud_buffer(
            bytearray(PLAIN_CLOUD_END), flow.peer, flow.session_id, flow.conn_id, traffic=flow.traffic,
        )
        if verified and flow.traffic is not None:
            self._accept_cloud_recovery(flow.traffic, flow.session_id)
        terminal = await self._reply_to_combined_end(data, combined, flow)
        if flow.traffic is not None:
            flow.traffic.combined_poll = None
        return terminal

    async def _relay_unmodified_cloud(self, data: bytes, flow: _CloudBoxFlow) -> None:
        flow.writer.write(data)
        flow.buffer.extend(data)
        self._cloud_partial_sessions.add(flow.session_id)
        verified = self._observe_cloud_buffer(
            flow.buffer, flow.peer, flow.session_id, flow.conn_id, traffic=flow.traffic,
        )
        if not flow.buffer:
            self._cloud_partial_sessions.discard(flow.session_id)
        await flow.writer.drain()
        if verified and flow.traffic is not None:
            self._accept_cloud_recovery(flow.traffic, flow.session_id)

    @staticmethod
    def _waits_for_plain_end(data: bytes, traffic: _SessionTraffic | None) -> bool:
        return (traffic is not None and traffic.combined_poll is not None
                and not traffic.combined_poll.interrupted
                and len(data) < len(PLAIN_CLOUD_END) and PLAIN_CLOUD_END.startswith(data))

    @staticmethod
    def _combined_end_candidate(
        data: bytes, buf: bytearray, traffic: _SessionTraffic | None,
    ) -> CombinedPoll | None:
        poll = traffic.combined_poll if traffic is not None else None
        if (poll is not None and not poll.interrupted and not buf and data.startswith(PLAIN_CLOUD_END)
                and data[len(PLAIN_CLOUD_END):] in {b"", b"\r", b"\n", b"\r\n"}):
            return poll
        return None

    async def _reply_to_combined_end(self, end: bytes, poll: CombinedPoll, flow: _CloudBoxFlow) -> str | None:
        """Release a terminal Cloud reply after one local dialogue, if one is needed."""
        writer_id = id(flow.writer)
        self._combined_reply_writers.add(writer_id)

        def claim_slot() -> None:
            poll.active = True

        delivery = self.twin_delivery
        device_id = self._bound_box_device(flow.session_id)
        epoch = self.mode_manager.cloud_epoch

        def can_send() -> bool:
            return (not poll.interrupted and delivery is not None and device_id is not None
                    and not _buffered_box_bytes(poll.reader) and not _buffered_box_bytes(flow.reader)
                    and not poll.reader.at_eof() and self._bound_box_device(flow.session_id) == device_id
                    and self._online_poll_can_send(delivery, flow.writer, device_id, epoch))

        try:
            sent = can_send() and await self._deliver_pending_for_poll(
                poll.frame, flow.writer, flow.session_id, conn_id=flow.conn_id, peer=flow.peer,
                hooks=_PollWriteHooks(claim_slot, can_send),
            )
            if sent and not await self._wait_for_combined_receipt(poll, flow.session_id):
                return "combined_receipt_timeout"
            flow.writer.write(end)
            poll.released.set()
            await flow.writer.drain()
            return None
        finally:
            poll.released.set()
            self._combined_reply_writers.discard(writer_id)

    async def _wait_for_combined_receipt(self, poll: CombinedPoll, session_id: str | None) -> bool:
        if poll.receipt.is_set():
            return True
        delivery = self.twin_delivery
        deadline = delivery.local_wire_deadline(session_id) if delivery is not None else None
        if deadline is None:
            return False
        try:
            return await asyncio.wait_for(poll.receipt.wait(), max(0, deadline - time.monotonic()))
        except TimeoutError:
            return False

    def _needs_cloud_verification(self, traffic: _SessionTraffic | None) -> bool:
        return (
            traffic is not None and self.mode_manager.is_hybrid_mode()
            and (not traffic.cloud_verified or self.mode_manager.fail_count > 0)
        )

    def _accept_cloud_recovery(self, traffic: _SessionTraffic, session_id: str | None) -> None:
        if traffic.probe is not None:
            if traffic.probe.expiry.done():
                return
            traffic.probe.stop_waiting()
        traffic.cloud_verified = True
        self._release_cloud_probe(session_id)
        self.mode_manager.record_success()
        self._close_idle_offline_connections()

    def _observe_cloud_buffer(
        self, buf: bytearray,
        peer: str | None, session_id: str | None, conn_id: int,
        *, traffic: _SessionTraffic | None = None,
    ) -> bool:
        """Parse only complete output frames without changing their byte order."""
        verify_response = self._needs_cloud_verification(traffic)
        verified = False
        while True:
            # A TCP read can split the delimiter after a complete XML frame.
            buf[:] = buf.lstrip(b"\r\n")
            frame = extract_frame_from_buffer(buf)
            if frame is None:
                return verified
            if verify_response and not verified:
                verified = native_frame_fields(frame, allow_repeated_identity=False) is not None
            self._note_recovery_ack(traffic, session_id, frame)
            self._observe_cloud_frame(frame, peer, session_id, conn_id)

    def _note_recovery_ack(self, traffic: _SessionTraffic | None, session_id: str | None, frame: bytes) -> None:
        match = traffic.live_ack.note_reply(frame) if traffic is not None else None
        if match is None or self._cloud_backlog is None or self._request_readback is None:
            return
        device_id, token, epoch = match
        if (epoch == self.mode_manager.cloud_epoch and self._recovery_flow_device(session_id) == device_id
                and self._cloud_backlog.recovery_refresh_token(device_id) == token):
            self._archive_refresh_ready = device_id, token, epoch

    def _bound_box_device(self, session_id: str | None) -> str | None:
        if session_id is None or self._device_id_provider is None:
            return None
        bound = self._box_devices.get(session_id)
        return bound if bound == self._device_id_provider() else None

    def _observe_box_identity(self, fields: dict[str, str], session_id: str) -> str | None:
        """Bind matching BOX identity from native evidence on this connection."""
        device_id = fields.get("ID_Device")
        bound = self._bound_box_device(session_id)
        if device_id is None:
            return bound if fields.get("Result") in {"ACK", "NACK"} else None
        expected = self._device_id_provider() if self._device_id_provider is not None else None
        if expected is None:
            return None
        if device_id != expected:
            self._box_devices[session_id] = None
            return None
        if session_id not in self._box_devices and fields.get("Result") not in {"ACK", "NACK", "END"}:
            self._box_devices[session_id] = device_id
            return device_id
        return bound

    def _observe_cloud_frame(
        self, frame_bytes: bytes, peer: str | None, session_id: str | None, conn_id: int,
    ) -> None:
        """Observe the exact complete frame submitted to the BOX socket."""
        self._capture_frame(frame_bytes, "cloud_to_box", conn_id=id(asyncio.current_task()), peer=peer)
        frame_text = frame_bytes.decode("utf-8", errors="replace")
        self.frames_received += 1
        if self.telemetry_collector is not None:
            self.telemetry_collector.record_response(frame_text, source="cloud", conn_id=conn_id)
            self.telemetry_collector.record_frame_direction("cloud_to_proxy")

        delivery = self.twin_delivery
        device_id = self._bound_box_device(session_id)
        if delivery is None or session_id is None or device_id is None:
            return
        fields = native_frame_fields(frame_bytes, allow_repeated_identity=False)
        delivery.observe_cloud_profile(frame_bytes, session_id, device_id)
        if fields is None or fields.get("ID_Device", device_id) != device_id:
            return
        if fields.get("Reason") == "Setting":
            self._track_cloud_setting(delivery, fields, frame_text, device_id, session_id)
        elif fields.get("Result") == "END":
            delivery.clear_cloud_inflight(session_id)

    def _track_cloud_setting(
        self, delivery: TwinDelivery, fields: dict[str, str], frame_text: str,
        device_id: str, session_id: str,
    ) -> None:
        table, key, value = fields.get("TblName"), fields.get("TblItem"), fields.get("NewValue")
        if not table or not key or value is None or fields.get("ID_Device") != device_id:
            delivery.set_cloud_inflight(session_id)
            return
        msg_id = self._wire_counter(fields.get("ID", ""))
        id_set = self._wire_counter(fields.get("ID_Set", ""))
        delivery.begin_cloud_setting(
            device_id=device_id, table=table, key=key, value=value, raw_text=frame_text,
            msg_id=msg_id, id_set=id_set,
            confirm=fields.get("Confirm", "New"), session_id=session_id,
        )
        self._track_phase_write(device_id, table, key, (msg_id, id_set))
        self._track_possible_sa(fields, device_id)

    @staticmethod
    def _wire_counter(value: str) -> int:
        return int(value) if len(value) <= 10 and value.isascii() and value.isdecimal() else 0

    async def _handle_twin_frames(
        self, frame_bytes: bytes, session_id: str | None, *, allow_local_receipt: bool = True,
        received_at: float | None = None,
    ) -> str | None:
        delivery = self.twin_delivery
        if delivery is None or session_id is None:
            return None
        fields = native_frame_fields(frame_bytes)
        if fields is None:
            return None
        device_id = self._observe_box_identity(fields, session_id)
        if device_id is None:
            return None

        counter = delivery.observe_box_profile(frame_bytes, session_id, device_id)
        delivery.observe_timer_event(
            device_id, session_id, fields, counter, received_at=received_at, allow_local_receipt=allow_local_receipt,
        )
        if counter is not None:
            await self._observe_box_event(
                delivery, fields, device_id, session_id, counter, allow_local_receipt=allow_local_receipt,
                received_at=received_at,
            )
        result = fields.get("Result")
        if result is None and fields.get("TblName") == _PHASE_TABLE:
            await self._observe_phase_table(delivery, device_id, fields)
        if result not in {"ACK", "NACK"}:
            return None
        receipt = native_receipt_fields(frame_bytes)
        if receipt is None:
            return None
        if result == "ACK" and receipt.get("Reason") == "Setting":
            acknowledged = delivery.mark_cloud_reason_setting(
                device_id, session_id=session_id, reply_fields=receipt,
            )
            if acknowledged is not None:
                setting, _ = acknowledged
                self._note_ack_readback(delivery, setting, device_id, receipt.get("Rdt", ""), cloud=True)
                return None
        elif result == "NACK" and delivery.acknowledge_cloud(
            device_id, session_id=session_id, result="nack", evidence="protocol_nack", reply_fields=receipt,
        ):
            return None
        return self._accept_local_reply(delivery, frame_bytes, device_id, session_id) if allow_local_receipt else None

    async def _observe_box_event(
        self, delivery: TwinDelivery, fields: dict[str, str], device_id: str, session_id: str,
        counter: int, *, allow_local_receipt: bool, received_at: float | None,
    ) -> None:
        event = parse_tbl_events_ack({**fields, "_table": fields.get("TblName")})
        source_dt = fields.get("DT")
        if event is not None:
            table, key, value = event["table"], event["key"], event["value"]
            delivery.match_cloud_tbl_events(
                device_id, table, key, value, session_id=session_id,
                source_dt=source_dt, event_id_set=counter, previous_value=event["previous_value"],
            )
            if allow_local_receipt:
                delivery.acknowledge_local_event(
                    device_id, table, key, value, session_id=session_id,
                    source_dt=source_dt, event_id_set=counter, previous_value=event["previous_value"],
                    received_at=received_at,
                )
        elif allow_local_receipt and fields.get("TblName") == "tbl_events":
            mode = parse_mode_start(fields.get("Type"), fields.get("Content"))
            if mode is not None:
                delivery.acknowledge_local_mode_start(
                    device_id, mode, source_dt, event_id_set=counter,
                    session_id=session_id, received_at=received_at,
                )
        # A matching event cannot supply its own pre-wire counter baseline.
        delivery.observe_box_frame(device_id, counter, source_dt, session_id=session_id, received_at=received_at)
        if event is not None:
            if (table, key) in PHASE_CALIBRATION_CONTROLS:
                await self._observe_phase_event(delivery, device_id, fields, key, value)
            else:
                await self._publish_confirmed_setting(device_id, table, key, value, source_dt=source_dt)

    def _accept_local_reply(
        self, delivery: TwinDelivery, frame_bytes: bytes, device_id: str, session_id: str,
    ) -> str | None:
        reply = delivery.local_protocol_reply(frame_bytes, session_id)
        if reply is None:
            return None
        if reply.get("event_confirmed") == "true":
            return "ack"
        pair = delivery.local_inflight_setting(session_id=session_id)
        if pair is None or pair[1] != device_id:
            return None
        setting, _ = pair
        if reply["result"] == "NACK":
            if delivery.acknowledge(
                setting.table, setting.key, session_id=session_id,
                result="nack", evidence="protocol_nack",
                receipt_echoed=reply.get("wire_echo") == "true",
            ):
                return "nack"
        elif delivery.acknowledge(
            setting.table, setting.key, session_id=session_id, receipt_dt=reply.get("rdt"),
            receipt_echoed=reply.get("wire_echo") == "true",
        ):
            self._note_ack_readback(delivery, setting, device_id, reply.get("rdt", ""))
            if reply.get("todo"):
                delivery.record_ack_box_observed(setting, device_id, session_id=session_id)
            else:
                delivery.record_ack_reason_setting(setting, device_id, session_id=session_id, terminal=False)
            return "ack"
        return None

    def _note_ack_readback(
        self, delivery: TwinDelivery, setting: TwinSetting, device_id: str, received_dt: str,
        *, cloud: bool = False,
    ) -> None:
        if self._accept_sa_ack(setting, delivery, device_id, received_dt):
            return
        self._expect_readback(delivery, setting, device_id, received_dt, cloud=cloud)

    def _accept_sa_ack(
        self, setting: TwinSetting, delivery: TwinDelivery, device_id: str, received_dt: str,
    ) -> bool:
        if (setting.table, setting.key) != _SA_TARGET[:2] or not same_setting_value(setting.value, _SA_TARGET[2]):
            return False
        refresh = self._pending_parameter_refresh()
        epoch, _ = delivery.box_readback_time(device_id, received_dt)
        if refresh is not None and refresh.device_id == device_id and refresh.clock_epoch == epoch:
            refresh.accepted = True
            self._finish_parameter_refresh(refresh)
        return True

    def _expect_readback(
        self, delivery: TwinDelivery, setting: TwinSetting, device_id: str, received_dt: str,
        *, cloud: bool,
    ) -> None:
        readback_enabled = self._request_readback is not None and not self.mode_manager.is_offline()
        phase_tracked = setting.table == _PHASE_TABLE and (device_id, setting.key) in self._phase_writes
        if not (readback_enabled or phase_tracked):
            return
        box_time = delivery.box_readback_time(device_id, received_dt)
        if phase_tracked:
            self._note_phase_ack(setting, device_id, received_dt, box_time, cloud=cloud)
        if readback_enabled:
            self._readback.note_ack(setting.table, setting.key, setting.value, box_time=box_time)

    def _track_phase_write(
        self, device_id: str, table: str, key: str, wire_identity: str | tuple[int, int],
    ) -> None:
        if self.on_phase_confirmation is None or (table, key) not in PHASE_CALIBRATION_CONTROLS:
            return
        lookup = device_id, key
        current = self._phase_writes.get(lookup)
        if current is not None and current.wire_identity == wire_identity and current.receipt is not None:
            return
        observation = self._phase_observations.get(lookup)
        baseline = None
        if (observation is not None and observation.value != "0"
                and time.monotonic() - observation.received_at < PARAMETER_READBACK_EVIDENCE_MAX_AGE_S):
            baseline = observation.timing
        self._phase_writes[lookup] = _PhaseWrite(wire_identity, nonzero_baseline=baseline)

    @staticmethod
    def _phase_value(key: str, value: Any) -> str | None:
        valid, normalized, _ = validate_setting_value(_PHASE_TABLE, key, value, power_limits=_PHASE_LIMITS)
        return str(normalized) if valid else None

    def _note_phase_ack(
        self, setting: TwinSetting, device_id: str, received_dt: str, box_time: tuple[int, float | None],
        *, cloud: bool,
    ) -> None:
        current = self._phase_writes.get((device_id, setting.key))
        wire_identity = (setting.msg_id, setting.id_set) if cloud else setting.audit_id
        if current is None or current.wire_identity != wire_identity or current.receipt is not None:
            return
        epoch, stamp = box_time
        if stamp is None and received_dt:
            return
        value = self._phase_value(setting.key, setting.value)
        if value is None:
            return
        stamp = stamp if stamp is not None else floor(time.time())
        baseline = current.nonzero_baseline
        if value == "0" and (
            baseline is None or baseline[0] != epoch
            or not 0 <= stamp - baseline[1] < PARAMETER_READBACK_EVIDENCE_MAX_AGE_S
        ):
            # A pre-existing effective zero also matches this write's value.
            return
        current.receipt = (epoch, stamp)
        current.pending_value = value
        current.expires_at = time.monotonic() + PARAMETER_READBACK_EVIDENCE_MAX_AGE_S

    @staticmethod
    def _phase_box_time(
        delivery: TwinDelivery, device_id: str, fields: dict[str, str],
    ) -> tuple[int, float] | None:
        if (fields.get("ID_Device") != device_id or fields.get("ID_SubD", "0") != "0"
                or fields.get("Reason") != "Table"):
            return None
        epoch, stamp = delivery.box_readback_time(device_id, fields.get("DT", ""))
        return (epoch, stamp) if stamp is not None else None

    async def _observe_phase_event(
        self, delivery: TwinDelivery, device_id: str, fields: dict[str, str], key: str, value: str,
    ) -> None:
        if self.on_phase_confirmation is None:
            return
        timing = self._phase_box_time(delivery, device_id, fields)
        normalized = self._phase_value(key, value)
        if timing is None or normalized is None:
            return
        await self._publish_phase_confirmation(device_id, key, normalized, timing, "setting_event")

    async def _observe_phase_table(
        self, delivery: TwinDelivery, device_id: str, fields: dict[str, str],
    ) -> None:
        if self.on_phase_confirmation is None:
            return
        timing = self._phase_box_time(delivery, device_id, fields)
        if timing is None:
            return
        received_at = time.monotonic()
        for key in _PHASE_KEYS.intersection(fields):
            lookup = device_id, key
            value = self._phase_value(key, fields[key])
            previous = self._phase_observations.get(lookup)
            if value is None:
                continue
            if previous is None or timing >= previous.timing:
                self._phase_observations[lookup] = _PhaseObservation(timing, value, received_at)
            elif value == "0":
                continue
            pending = self._phase_writes.get(lookup)
            if (pending is None or pending.receipt is None or pending.pending_value is None
                    or received_at >= pending.expires_at
                    or timing[0] != pending.receipt[0] or timing[1] <= pending.receipt[1]
                    or pending.pending_value != value):
                continue
            pending.pending_value = None
            await self._publish_phase_confirmation(device_id, key, value, timing, "ack_and_table")

    def _pending_parameter_refresh(self) -> _SentParameterRefresh | None:
        refresh = self._sent_parameter_refresh
        if refresh is not None and time.monotonic() >= refresh.deadline:
            self._sent_parameter_refresh = None
        return self._sent_parameter_refresh

    def parameter_refresh_in_flight(self) -> bool:
        """An existing SA covers both daily and reactive scheduling."""
        return self._pending_parameter_refresh() is not None or self._readback.has_active_batch()

    def _finish_parameter_refresh(self, refresh: _SentParameterRefresh) -> None:
        if refresh.accepted and refresh.has_parameters:
            self._sent_parameter_refresh = None
            if self._on_sa_confirmed is not None:
                self._on_sa_confirmed(time.time())

    def _track_possible_sa(self, fields: dict[str, str], device_id: str) -> None:
        if (fields.get("TblName"), fields.get("TblItem")) == _SA_TARGET[:2] and same_setting_value(
            fields.get("NewValue", ""), _SA_TARGET[2],
        ):
            self._track_sa_sent(device_id, fields.get("DT", ""))

    def _track_sa_sent(self, device_id: str, wire_dt: str) -> None:
        delivery = self.twin_delivery
        if delivery is not None and self._pending_parameter_refresh() is None:
            epoch, source_stamp = delivery.box_readback_time(device_id, wire_dt)
            self._sent_parameter_refresh = _SentParameterRefresh(
                device_id, epoch, source_stamp, time.monotonic() + SA_READBACK_RESPONSE_S,
            )
        if self._readback.mark_sent():
            self._note_parameter_readback_sent(device_id)

    def _note_parameter_readback_sent(self, device_id: str) -> None:
        for key in _PHASE_KEYS:
            phase = self._phase_writes.get((device_id, key))
            if phase is None or phase.receipt is None or phase.pending_value is None:
                continue
            deadline = self._readback.response_deadline_for(
                _PHASE_TABLE, key, phase.pending_value, box_epoch=phase.receipt[0],
            )
            if deadline is not None:
                phase.expires_at = max(phase.expires_at, deadline)

    async def _publish_phase_confirmation(
        self, device_id: str, key: str, value: str, timing: tuple[int, float], evidence: str,
    ) -> None:
        callback = self.on_phase_confirmation
        lookup = device_id, key
        previous = self._phase_confirmations.get(lookup)
        if callback is None or previous is not None and timing <= previous:
            return
        self._phase_confirmations[lookup] = timing
        if evidence == "setting_event":
            pending = self._phase_writes.get(lookup)
            if pending is not None and pending.receipt is not None and timing >= pending.receipt:
                pending.pending_value = None
        source_dt = datetime.fromtimestamp(timing[1], timezone.utc).isoformat()
        try:
            await callback(device_id, key, value, source_dt, evidence)
        except Exception:  # noqa: BLE001
            logger.exception("Confirmed phase publish failed for %s:%s", device_id, key)

    async def _publish_confirmed_setting(
        self,
        device_id: str | None,
        table: str,
        key: str,
        value: Any,
        source_dt: str | None = None,
    ) -> None:
        if self.on_confirmed_setting is None or not device_id:
            return
        try:
            if source_dt is None:
                await self.on_confirmed_setting(device_id, table, key, value)
            else:
                await self.on_confirmed_setting(device_id, table, key, value, source_dt=source_dt)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "Confirmed setting publish failed for %s:%s=%s: %s",
                table,
                key,
                value,
                exc,
            )

    async def _deliver_pending_for_poll(
        self,
        poll: bytes,
        box_writer: asyncio.StreamWriter,
        session_id: str | None,
        *,
        conn_id: int | None = None,
        peer: str | None = None,
        offline: bool = False,
        transport_block: str | None = None,
        buffered_reply: bool = False,
        hooks: _PollWriteHooks | None = None,
    ) -> bool:
        """Use a qualified BOX poll slot for exactly one local Setting."""
        delivery = self.twin_delivery
        device_id = self._bound_box_device(session_id)
        writer_id = id(box_writer)
        if delivery is None:
            return False
        request_readback = self._request_readback
        recovery_token = self._archive_refresh_token(device_id, offline)
        automatic = self._automatic_readback_due(self._readback_due(recovery_token, offline=offline))
        if device_id is None:
            expected = self._device_id_provider() if self._device_id_provider is not None else None
            if expected is not None and (automatic or delivery.has_pending(expected)):
                reason = "poll_malformed" if native_frame_fields(poll) is None else "box_identity_unbound"
                self._record_transport_skip(delivery, (expected, session_id), reason, automatic=automatic)
            return False
        if box_writer.is_closing():
            transport_block = "box_socket_closing"
        elif offline and writer_id in self._offline_reply_deadlines:
            transport_block = "offline_exchange_active"
        elif offline and not self.mode_manager.is_offline():
            transport_block = "offline_mode_changed"
        elif not offline and session_id is not None and session_id == self._hybrid_probe:
            transport_block = "cloud_recovery_probe"
        elif any(self._bound_box_device(flow) == device_id for flow in self._cloud_partial_sessions):
            transport_block = "cloud_partial_frame"
        if not delivery.valid_local_poll(poll, device_id):
            self._record_transport_skip(delivery, (device_id, session_id), "poll_unqualified", automatic=automatic)
            return False
        if transport_block is not None:
            self._record_transport_skip(delivery, (device_id, session_id), transport_block, automatic=automatic)
            return False
        admitted: TwinSetting | None = None

        def admit_readback() -> bool:
            nonlocal admitted
            if request_readback is not None and self._readback_due(recovery_token):
                admitted = request_readback()
            return admitted is not None

        try:
            pending = await delivery.deliver_pending(
                device_id, session_id=session_id, admit_if_idle=admit_readback if automatic else None,
                online_poll=poll.rstrip(b"\r\n") if not offline else None,
                buffered_reply=buffered_reply,
            )
            if not pending:
                return False
            setting = pending[0]
            frame = await self._prepare_local_setting(
                delivery, setting, box_writer, session_id, _PollReadback(offline, recovery_token, admitted), hooks,
            )
        except ValueError:
            delivery.record_poll_skip(device_id, session_id, "local_wire_invalid", stage="transport")
            return False
        finally:
            if admitted is not None:
                delivery.discard_unsent(admitted, "readback_send_aborted")
        if hooks is not None:
            hooks.before_write()
        box_writer.write(frame)
        self._track_phase_write(device_id, setting.table, setting.key, setting.audit_id)
        delivery.record_injected_box(setting, device_id, session_id=session_id or "")
        self._track_local_sa(setting, device_id, frame)
        self._capture_frame(frame, "proxy_to_box", conn_id=conn_id, peer=peer)
        deadline = self._local_dispatch_deadline(delivery, session_id, offline, hooks)
        await self._drain_local_dispatch(box_writer, deadline, offline)
        return True

    @staticmethod
    def _local_dispatch_deadline(
        delivery: TwinDelivery, session_id: str | None, offline: bool, hooks: _PollWriteHooks | None,
    ) -> float | None:
        if offline or (hooks is not None and hooks.guard is not None):
            return delivery.local_wire_deadline(session_id)
        return None

    async def _drain_local_dispatch(
        self, box_writer: asyncio.StreamWriter, deadline: float | None, offline: bool,
    ) -> None:
        if deadline is None:
            await box_writer.drain()
            return
        if offline:
            self._offline_reply_deadlines[id(box_writer)] = deadline
        await asyncio.wait_for(box_writer.drain(), max(0, deadline - time.monotonic()))

    def _archive_refresh_token(self, device_id: str | None, offline: bool) -> int | None:
        backlog = self._cloud_backlog
        ready = self._archive_refresh_ready
        if (offline or self.mode_manager.is_offline() or backlog is None or device_id is None
                or ready is None or ready[0] != device_id or ready[2] != self.mode_manager.cloud_epoch):
            return None
        return ready[1] if backlog.recovery_refresh_token(device_id) == ready[1] else None

    async def _prepare_local_setting(
        self, delivery: TwinDelivery, setting: TwinSetting, box_writer: asyncio.StreamWriter,
        session_id: str | None, readback: _PollReadback, hooks: _PollWriteHooks | None,
    ) -> bytes:
        """Make the one-shot claim durable before the SA write can reach the BOX."""
        epoch = self.mode_manager.cloud_epoch
        guard = hooks.guard if hooks is not None else None
        claim = None
        try:
            frame = delivery.build_local_frame(setting, session_id)
            claim = await self._claim_archive_refresh(setting, readback.recovery_token, readback.admitted)
            self._check_poll_wire_guard(guard)
            if claim is not None and not self._online_poll_can_send(delivery, box_writer, setting.device_id, epoch):
                raise ValueError("Poll slot invalidated while preparing archive recovery SA")
            delivery.bind_local_wire(
                setting, frame, session_id=session_id, retain_receipt=readback.offline or guard is not None,
            )
        except ValueError:
            await self._undo_pre_wire_setting(delivery, setting, session_id, guard is not None, claim)
            raise
        return frame

    async def _undo_pre_wire_setting(
        self, delivery: TwinDelivery, setting: TwinSetting, session_id: str | None,
        guarded: bool, claimed_token: int | None,
    ) -> None:
        if guarded:
            delivery.release_unsent_selection(setting, session_id)
        if claimed_token is not None:
            await self._restore_archive_refresh(setting.device_id, claimed_token)

    @staticmethod
    def _check_poll_wire_guard(guard: Callable[[], bool] | None) -> None:
        if guard is not None and not guard():
            raise ValueError("BOX and Cloud streams changed before combined poll dispatch")

    def _online_poll_can_send(
        self, delivery: TwinDelivery, box_writer: asyncio.StreamWriter, device_id: str, epoch: int,
    ) -> bool:
        return (not box_writer.is_closing() and not self.mode_manager.is_offline()
                and self.mode_manager.cloud_epoch == epoch and not delivery.is_cloud_inflight(device_id)
                and not any(self._bound_box_device(flow) == device_id for flow in self._cloud_partial_sessions))

    async def _claim_archive_refresh(
        self, setting: TwinSetting, token: int | None, admitted: TwinSetting | None,
    ) -> int | None:
        backlog = self._cloud_backlog
        if backlog is None or token is None or (setting.table, setting.key, setting.value) != _SA_TARGET:
            return None
        if self._archive_refresh_token(setting.device_id, offline=False) != token:
            if admitted is not None:
                raise ValueError("Archive recovery SA no longer has live confirmation")
            return None
        try:
            claimed = await backlog.claim_recovery_refresh(setting.device_id, token)
        except (OSError, sqlite3.Error) as exc:
            if admitted is not None:
                raise ValueError("Archive recovery SA claim could not be persisted") from exc
            return None
        if not claimed and admitted is not None:
            raise ValueError("Archive recovery SA has already been claimed or replaced")
        return token if claimed else None

    async def _restore_archive_refresh(self, device_id: str, token: int) -> None:
        if self._cloud_backlog is not None:
            try:
                await self._cloud_backlog.restore_recovery_refresh(device_id, token)
            except (OSError, sqlite3.Error):
                logger.exception("Could not restore archive recovery SA after pre-wire failure")

    def _automatic_readback_due(self, needs_readback: bool) -> bool:
        return needs_readback and self._request_readback is not None and not self.parameter_refresh_in_flight()

    def _readback_due(self, recovery_token: int | None, *, offline: bool = False) -> bool:
        return not offline and (recovery_token is not None or self._readback.is_due())

    @staticmethod
    def _record_transport_skip(
        delivery: TwinDelivery, endpoint: tuple[str, str | None], reason: str, *, automatic: bool,
    ) -> None:
        record = delivery.record_readback_poll_skip if automatic else delivery.record_poll_skip
        record(*endpoint, reason, stage="transport")

    def _track_local_sa(self, setting: TwinSetting, device_id: str, frame: bytes) -> None:
        if (setting.table, setting.key, setting.value) == _SA_TARGET:
            wire_fields = native_frame_fields(frame, allow_repeated_identity=False)
            self._track_sa_sent(device_id, (wire_fields or {}).get("DT", ""))

    def poll_readback_timeouts(self) -> None:
        """Expire outstanding synchronization reads while the BOX is quiet."""
        self._readback.poll_timeouts()

    def _parameter_readback_context(
        self, fields: dict[str, str], session_id: str | None,
    ) -> tuple[str, tuple[int, float | None]] | None:
        device_id = self._bound_box_device(session_id)
        delivery = self.twin_delivery
        if ((self._request_readback is not None or self._on_sa_confirmed is not None)
                and delivery is not None and device_id
                and fields.get("ID_Device") == device_id
                and fields.get("ID_SubD", "0") == "0"):
            return device_id, delivery.box_readback_time(device_id, fields.get("DT", ""))
        return None

    def _observe_parameter_readback(self, frame: _BoxFrameObservation, session_id: str | None) -> None:
        context = self._parameter_readback_context(frame.fields, session_id)
        if context is not None:
            device_id, box_time = context
            self._readback.observe_with_aliases(frame.fields, box_time=box_time, actual_aliases=frame.actual_aliases)
            self._observe_sa_response(frame.fields, device_id, box_time)

    def _observe_local_sa_response(
        self, frame: _BoxFrameObservation | None, session_id: str | None,
    ) -> None:
        if frame is None:
            return
        context = self._parameter_readback_context(frame.fields, session_id)
        if context is not None:
            self._observe_sa_response(frame.fields, *context)

    def _observe_sa_response(
        self, fields: dict[str, str], device_id: str, box_time: tuple[int, float | None],
    ) -> None:
        refresh = self._pending_parameter_refresh()
        epoch, stamp = box_time
        if (refresh is None or refresh.device_id != device_id or refresh.clock_epoch != epoch
                or stamp is None or refresh.source_stamp is None or stamp < refresh.source_stamp
                or fields.get("Reason") != "Table" or fields.get("Result") is not None):
            return
        table = fields.get("TblName", "")
        if table == "tbl_events":
            change = parse_parameter_change(fields.get("Type", ""), fields.get("Content", ""))
            if (change is not None and change[:2] == _SA_TARGET[:2]
                    and same_setting_value(change[2], _SA_TARGET[2])):
                refresh.accepted = True
        elif _READBACK_KEYS.get(table, set()).intersection(fields):
            refresh.has_parameters = True
        self._finish_parameter_refresh(refresh)

    async def _process_frame(self, frame_bytes: bytes) -> _BoxFrameObservation | None:
        """Publish only native BOX frames whose outer checksum validates."""
        self.frames_received += 1
        if self.on_frame is None and self._request_readback is None and self._on_sa_confirmed is None:
            return None
        fields = native_frame_fields(frame_bytes)
        if fields is None:
            return None
        actual_aliases = None
        try:
            if self.on_frame is None:
                return _BoxFrameObservation(fields)
            fields, parsed = self._observation_payload(frame_bytes, fields)
            if parsed and not self._is_transport_frame(parsed):
                await self.on_frame(parsed)
                actual_aliases = self._accepted_actual_aliases(fields)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Frame parse error: %s", exc)
        return _BoxFrameObservation(fields, actual_aliases)

    @staticmethod
    def _observation_payload(
        frame: bytes, fields: dict[str, str],
    ) -> tuple[dict[str, str], dict[str, Any]]:
        parsed = parse_xml_frame(frame.decode("utf-8", errors="replace"))
        if fields.get("Result") == "ACK" and fields.get("Reason") == "Table":
            receipt = native_receipt_fields(frame)
            if receipt is not None and receipt.get("Reason") == "Setting":
                # The native combined receipt contains an independent Actual table.
                parsed.pop("Result", None)
                parsed.pop("Rdt", None)
                if fields.get("TblName") == "tbl_actual":
                    fields = {key: value for key, value in fields.items() if key not in {"Result", "Rdt"}}
        return fields, parsed

    def _accepted_actual_aliases(self, fields: dict[str, str]) -> dict[tuple[str, str], str] | None:
        device_id = fields.get("ID_Device")
        if self._actual_readbacks is not None and fields.get("TblName") == "tbl_actual" and device_id:
            # Snapshot before another BOX callback can supersede processor evidence.
            return self._actual_readbacks(device_id, fields)
        return None

    def _capture_frame(
        self,
        frame_bytes: bytes,
        direction: str,
        conn_id: int | None = None,
        peer: str | None = None,
    ) -> None:
        if self.frame_capture is None:
            self._log_frame_payload(frame_bytes, direction, conn_id=conn_id, peer=peer)
            return
        try:
            raw = frame_bytes.decode("utf-8", errors="replace")
            parsed = parse_xml_frame(raw)
            device_id = str(parsed.get("_device_id") or "")
            table = self._effective_table_name(parsed, raw)
            self._log_frame_payload(frame_bytes, direction, conn_id=conn_id, peer=peer)
            self.frame_capture.capture(
                device_id=device_id or None,
                table=table or None,
                raw=raw,
                raw_bytes=frame_bytes,
                parsed=parsed,
                direction=direction,
                conn_id=conn_id,
                peer=peer,
                length=len(frame_bytes),
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("_capture_frame error: %s", exc)

    def _log_frame_payload(
        self,
        frame_bytes: bytes,
        direction: str,
        conn_id: int | None = None,
        peer: str | None = None,
    ) -> None:
        if not logger.isEnabledFor(logging.DEBUG):
            return

        payload = frame_bytes.decode("utf-8", errors="replace")
        parsed = parse_xml_frame(payload)
        table = self._effective_table_name(parsed, payload)
        device_id = str(parsed.get("_device_id") or "")

        logger.debug(
            "📦 FRAME direction=%s table=%s device_id=%s peer=%s conn_id=%s len=%d payload=%s",
            direction,
            table or "unknown",
            device_id or "unknown",
            peer or "unknown",
            conn_id,
            len(frame_bytes),
            payload,
        )

        if logger.isEnabledFor(TRACE_LEVEL):
            logger.log(
                TRACE_LEVEL,
                "📦 FRAME RAW direction=%s table=%s bytes_hex=%s",
                direction,
                table or "unknown",
                frame_bytes.hex(),
            )

    @staticmethod
    def _effective_table_name(parsed: dict[str, Any], payload: str) -> str:
        result = str(parsed.get("Result") or "")
        if result in BOX_POLL_RESULTS | TRANSPORT_RESULT_VALUES:
            return result
        return str(parsed.get("_table") or infer_table_name(payload) or "")

    @staticmethod
    def _is_transport_frame(parsed: dict[str, Any]) -> bool:
        result = str(parsed.get("Result") or "")
        if result in TRANSPORT_RESULT_VALUES:
            return True

        if result in BOX_POLL_RESULTS:
            publishable_keys = [
                key
                for key in parsed
                if not key.startswith("_") and key not in TRANSPORT_METADATA_KEYS
            ]
            return not publishable_keys

        keys = {key for key in parsed if not key.startswith("_")}
        if {"TblItem", "NewValue"}.issubset(keys) and keys & {
            "Confirm",
            "ID",
            "ID_Server",
            "TSec",
            "mytimediff",
        }:
            return True

        return False

    async def _pipe_box_offline(
        self,
        box_reader: asyncio.StreamReader,
        box_writer: asyncio.StreamWriter,
        peer: tuple,
        session_id: str | None = None,
    ) -> str | None:
        """Serve a local BOX socket, limiting the first frame in hybrid fallback."""
        logger.info("OFFLINE mode: handling Box connection from %s:%s (session=%s)", *peer[:2], session_id)
        conn_id = id(asyncio.current_task())
        peer_str = f"{peer[0]}:{peer[1]}"
        buf = bytearray()
        disconnect_reason = None
        first_frame_deadline: float | None = None
        if self.mode_manager.is_hybrid_mode():
            first_frame_deadline = time.monotonic() + self.config.hybrid_box_first_frame_timeout
        try:
            while True:
                data = await self._read_offline_box(box_reader, box_writer, first_frame_deadline)
                if not data:
                    break
                received_at = time.monotonic()
                buf.extend(data)
                close = await self._handle_offline_frames(
                    buf, box_writer, session_id, conn_id=conn_id, peer=peer_str, received_at=received_at,
                )
                if close is None:
                    continue
                first_frame_deadline = None
                if close:
                    break
        except _OfflineFirstFrameTimeout:
            logger.warning("Hybrid offline first BOX frame timed out (session=%s)", session_id)
            disconnect_reason = "offline_first_frame_timeout"
        except asyncio.TimeoutError:
            logger.warning("Offline Setting reply timed out (session=%s)", session_id)
            if self.twin_delivery is not None:
                self.twin_delivery.poll_timeouts()
        except (asyncio.IncompleteReadError, ConnectionResetError, OSError):
            pass
        finally:
            await self._close_offline_box(box_writer, immediate=disconnect_reason == "offline_first_frame_timeout")
            logger.info("BOX disconnected (offline): %s:%s", *peer[:2])
        return disconnect_reason

    async def _read_offline_box(
        self, box_reader: asyncio.StreamReader, box_writer: asyncio.StreamWriter, first_frame_deadline: float | None,
    ) -> bytes:
        """Preserve a pending Setting deadline and the initial hybrid receive budget."""
        setting_deadline = self._offline_reply_deadlines.get(id(box_writer))
        if setting_deadline is not None:
            return await asyncio.wait_for(box_reader.read(4096), max(0, setting_deadline - time.monotonic()))
        if first_frame_deadline is None or self.mode_manager.force_offline_enabled():
            return await box_reader.read(4096)
        try:
            return await asyncio.wait_for(box_reader.read(4096), max(0, first_frame_deadline - time.monotonic()))
        except asyncio.TimeoutError as exc:
            if self.mode_manager.force_offline_enabled():
                return await box_reader.read(4096)
            raise _OfflineFirstFrameTimeout from exc

    async def _close_offline_box(self, box_writer: asyncio.StreamWriter, *, immediate: bool) -> None:
        deadline = self._offline_reply_deadlines.pop(id(box_writer), None)
        box_writer.close()
        close_timeout = None if deadline is None else max(0, deadline - time.monotonic())
        if immediate:
            close_timeout = 0
        try:
            await asyncio.wait_for(box_writer.wait_closed(), close_timeout)
        except asyncio.TimeoutError:
            box_writer.transport.abort()
        except Exception as exc:  # noqa: BLE001
            logger.debug("wait_closed error in offline pipe: %s", exc)

    async def _handle_offline_frames(
        self,
        buf: bytearray,
        box_writer: asyncio.StreamWriter,
        session_id: str | None = None,
        *,
        conn_id: int | None = None,
        peer: str | None = None,
        received_at: float | None = None,
    ) -> bool | None:
        """Return None until a frame completes, otherwise whether the exchange is terminal."""
        close = None
        while True:
            buf[:] = buf.lstrip(b"\r\n")
            frame_bytes = extract_frame_from_buffer(buf)
            if frame_bytes is None:
                return close
            close = False
            text = frame_bytes.decode("utf-8", errors="replace")
            parsed = parse_xml_frame(text)
            table = self._effective_table_name(parsed, text)
            self._capture_frame(frame_bytes, "box_to_proxy", conn_id=conn_id, peer=peer)
            if box_writer.is_closing():
                return True
            deadline = self._offline_reply_deadlines.get(id(box_writer))
            if deadline is None:
                if not await self._handle_regular_offline_frame(
                    frame_bytes, table, box_writer, session_id, conn_id=conn_id, peer=peer,
                    received_at=received_at, buffered=bool(buf.strip()),
                ):
                    return True
                continue

            # Keep the existing terminal deadline through receipt processing and END drain.
            remaining = max(0, deadline - time.monotonic())
            reply = await asyncio.wait_for(
                self._handle_twin_frames(frame_bytes, session_id, received_at=received_at), remaining,
            )
            if reply == "ack":
                end = build_end_time_frame(getactual=False)
                box_writer.write(end)
                self._capture_frame(end, "proxy_to_box", conn_id=conn_id, peer=peer)
                await asyncio.wait_for(box_writer.drain(), max(0, deadline - time.monotonic()))
                await asyncio.wait_for(self._process_frame(frame_bytes), max(0, deadline - time.monotonic()))
                return True
            if reply == "nack":
                return True
            box_observation = await asyncio.wait_for(
                self._process_frame(frame_bytes), max(0, deadline - time.monotonic()),
            )
            self._observe_local_sa_response(box_observation, session_id)

    async def _handle_regular_offline_frame(
        self, frame: bytes, table: str, box_writer: asyncio.StreamWriter, session_id: str | None,
        *, conn_id: int | None, peer: str | None, received_at: float | None, buffered: bool,
    ) -> bool:
        persisted, observed = await self._persist_offline_history(frame, table)
        if not persisted:
            return False
        box_observation = None if observed else await self._process_frame(frame)
        await self._handle_twin_frames(frame, session_id, received_at=received_at)
        self._observe_local_sa_response(box_observation, session_id)
        # A reply buffered before the Setting cannot acknowledge it.
        sent = (table in BOX_POLL_RESULTS and not buffered and await self._deliver_pending_for_poll(
            frame, box_writer, session_id, conn_id=conn_id, peer=peer, offline=True,
        ))
        if not sent and not box_writer.is_closing():
            ack = build_local_ack(table)
            box_writer.write(ack)
            self._capture_frame(ack, "proxy_to_box", conn_id=conn_id, peer=peer)
            await box_writer.drain()
        return True

    async def _persist_offline_history(self, frame: bytes, table: str) -> tuple[bool, bool]:
        backlog = self._cloud_backlog
        if backlog is None or table not in HISTORY_TABLES:
            return True, False
        async with self._archive_order:
            observed = self._device_id_provider is not None and self._device_id_provider() is None
            if observed:
                # The application callback binds the first observed BOX.
                await self._process_frame(frame)
            return await self._store_history(backlog, frame), observed
