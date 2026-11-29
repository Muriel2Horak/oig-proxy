"""Exercise the durable measurement FIFO against a real SQLite file."""

import asyncio
from contextlib import closing
import sqlite3

import pytest

from proxy.cloud_backlog import BacklogEntry, CloudBacklog


@pytest.mark.asyncio
async def test_committed_frames_keep_fifo_order_and_exact_bytes_after_reopen(tmp_path):
    """Persist identity, sequence, and original wire bytes until acknowledged."""
    path = str(tmp_path / "backlog.db")
    store = CloudBacklog(path)
    assert not store.pending
    await store.open()
    assert not store.pending
    assert await store.oldest("box-a") is None

    await store.put("box-a", b"<Frame>first</Frame>\r\n")
    await store.put("box-b", b"<Frame>second</Frame>\n")
    await store.put("box-b", b"<Frame>third</Frame>\n")
    first = await store.oldest("box-a")
    assert first is not None
    assert store.pending
    await store.close()

    store = CloudBacklog(path)
    await store.open()
    assert store.pending
    assert store.pending_for("box-a") and store.pending_for("box-b")
    assert not store.pending_for("another-box")
    assert await store.oldest("box-a") == first
    assert first.device_id == "box-a"
    assert first.frame == b"<Frame>first</Frame>\r\n"
    assert not await store.acknowledge("box-a", first.sequence + 1)
    assert not await store.acknowledge("box-a", first.sequence - 1)

    second = await store.oldest("box-b")
    assert second is not None
    assert second.sequence > first.sequence
    assert second.device_id == "box-b"
    assert second.frame == b"<Frame>second</Frame>\n"
    assert not await store.acknowledge("box-b", second.sequence + 1)
    assert await store.acknowledge("box-b", second.sequence)
    assert await store.oldest("box-a") == first
    assert await store.acknowledge("box-a", first.sequence)
    assert not store.pending_for("box-a")
    third = await store.oldest("box-b")
    assert third is not None
    assert third.frame == b"<Frame>third</Frame>\n"
    assert await store.acknowledge("box-b", third.sequence)
    assert not store.pending
    assert await store.oldest("box-a") is None
    await store.close()


@pytest.mark.asyncio
async def test_deduplication_only_removes_delimiters_within_same_device_and_pending_rows(tmp_path):
    """Keep the original bytes and allow identical samples after delivery."""
    store = CloudBacklog(str(tmp_path / "backlog.db"))
    await store.open()
    await asyncio.gather(
        store.put("box-a", b"wire data\r\n"),
        store.put("box-a", b"wire data\n"),
        store.put("box-b", b"wire data"),
        store.put("box-a", b"wire data \n"),
    )
    rows = []
    for device in ("box-a", "box-b"):
        while (entry := await store.oldest(device)) is not None:
            rows.append(entry)
            assert await store.acknowledge(device, entry.sequence)
    assert [(row.device_id, row.frame) for row in rows] == [
        ("box-a", b"wire data\r\n"),
        ("box-a", b"wire data \n"),
        ("box-b", b"wire data"),
    ]

    await store.put("box-a", b"wire data")
    later = await store.oldest("box-a")
    assert later is not None
    assert later.sequence > max(entry.sequence for entry in rows)
    assert later.frame == b"wire data"
    await store.close()


@pytest.mark.asyncio
async def test_cancelled_put_can_commit_without_leaving_pending_false(tmp_path):
    """Cancel the caller while SQLite is waiting on a different writer."""
    path = str(tmp_path / "backlog.db")
    store = CloudBacklog(path)
    await store.open()
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        put = asyncio.create_task(store.put("box-a", b"test\r\n"))
        for _ in range(10):
            if store.pending_for("box-a"):
                break
            await asyncio.sleep(0)
        assert store.pending_for("box-a")
        assert not store.pending_for("box-b")
        put.cancel()
        with pytest.raises(asyncio.CancelledError):
            await put
        assert store.pending_for("box-a")
        writer.rollback()

    entry = await store.oldest("box-a")
    assert entry is not None
    assert entry.frame == b"test\r\n"
    assert store.pending
    await store.close()


@pytest.mark.asyncio
async def test_close_waits_for_cancelled_acknowledgment_to_finish(tmp_path):
    """A cancellation during deletion preserves the rest of the durable FIFO."""
    path = str(tmp_path / "backlog.db")
    store = CloudBacklog(path)
    await store.open()
    await store.put("box-a", b"first")
    await store.put("box-b", b"second")
    entry = await store.oldest("box-a")
    assert entry is not None
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        acknowledge = asyncio.create_task(store.acknowledge("box-a", entry.sequence))
        await asyncio.sleep(0)
        acknowledge.cancel()
        with pytest.raises(asyncio.CancelledError):
            await acknowledge
        assert store.pending
        writer.rollback()
    await store.close()

    await store.open()
    next_entry = await store.oldest("box-b")
    assert next_entry is not None
    assert next_entry.sequence > entry.sequence
    assert next_entry.frame == b"second"
    assert store.pending
    await store.close()


@pytest.mark.asyncio
async def test_failed_insert_or_delete_does_not_report_success(tmp_path):
    """Surface failed commits to callers without clearing a durable entry."""
    path = str(tmp_path / "backlog.db")
    store = CloudBacklog(path)
    await store.open()
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("""
            CREATE TRIGGER reject_insert BEFORE INSERT ON cloud_backlog
            BEGIN SELECT RAISE(ABORT, 'injected insert failure'); END
        """)
        with pytest.raises(sqlite3.IntegrityError, match="injected insert failure"):
            await store.put("box-a", b"wire data")
        assert not store.pending

        writer.execute("DROP TRIGGER reject_insert")
        await store.put("box-a", b"wire data")
        entry = await store.oldest("box-a")
        assert entry is not None
        writer.execute("""
            CREATE TRIGGER reject_delete BEFORE DELETE ON cloud_backlog
            BEGIN SELECT RAISE(ABORT, 'injected delete failure'); END
        """)
        with pytest.raises(sqlite3.IntegrityError, match="injected delete failure"):
            await store.acknowledge("box-a", entry.sequence)
        assert store.pending
        assert await store.oldest("box-a") == entry
    await store.close()


def test_backlog_entry_defaults_to_no_reserved_attempts():
    """Keep construction by old three-field callers compatible."""
    assert BacklogEntry(7, "box-a", b"original").attempts == 0


@pytest.mark.asyncio
async def test_legacy_database_migrates_attempts_without_changing_original_rows(tmp_path):
    """Append bookkeeping while preserving exact old-version SELECT results."""
    path = str(tmp_path / "backlog.db")
    with closing(sqlite3.connect(path)) as legacy:
        legacy.execute("""
            CREATE TABLE cloud_backlog (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id TEXT NOT NULL,
                frame BLOB NOT NULL,
                frame_key BLOB NOT NULL,
                UNIQUE (device_id, frame_key)
            )
        """)
        legacy.execute(
            "INSERT INTO cloud_backlog (sequence, device_id, frame, frame_key) VALUES (?, ?, ?, ?)",
            (7, "box-a", b"original\r\n", b"original"),
        )
        legacy.commit()

    store = CloudBacklog(path)
    await store.open()
    assert store.recovery_refresh_token("box-a") is None
    entry = await store.oldest("box-a")
    assert entry is not None and entry.attempts == 0
    assert (entry.sequence, entry.device_id, entry.frame) == (7, "box-a", b"original\r\n")
    assert await store.reserve_attempt("box-a", entry.sequence, 2) == 1
    await store.close()

    with closing(sqlite3.connect(path)) as legacy:
        assert legacy.execute("SELECT sequence, device_id, frame FROM cloud_backlog").fetchall() == [
            (7, "box-a", b"original\r\n"),
        ]
        legacy.execute(
            "INSERT INTO cloud_backlog (device_id, frame, frame_key) VALUES (?, ?, ?)",
            ("box-b", b"old-writer", b"old-writer"),
        )
        legacy.commit()

    await store.open()
    restored = await store.oldest("box-a")
    added = await store.oldest("box-b")
    assert restored is not None and restored.attempts == 1
    assert added is not None and added.attempts == 0
    await store.close()


async def _reject_history_head(store, device_id="box-a"):
    entry = await store.oldest(device_id)
    assert entry is not None
    assert await store.reserve_attempt(device_id, entry.sequence, 2) == 1
    assert await store.reserve_attempt(device_id, entry.sequence, 2) == 2
    return entry, await store.discard_nack(device_id, entry.sequence, 3)


@pytest.mark.asyncio
async def test_repeated_nacks_abandon_only_the_frozen_device_batch(tmp_path):
    """Preserve the NACK streak and batch boundary across restarts and new writes."""
    path = str(tmp_path / "backlog.db")
    store = CloudBacklog(path)
    await store.open()
    for payload in (b"one", b"two", b"three", b"four", b"five"):
        await store.put("box-a", payload)
    await store.put("box-b", b"independent")

    first, result = await _reject_history_head(store)
    assert result.removed and result.abandoned_remaining is None
    duplicate = await store.discard_nack("box-a", first.sequence, 3)
    assert not duplicate.removed and duplicate.abandoned_remaining is None
    await store.put("box-a", b"next batch")
    second, result = await _reject_history_head(store)
    assert second.frame == b"two"
    assert result.removed and result.abandoned_remaining is None
    assert store.recovery_refresh_token("box-a") is None
    await store.close()

    reopened = CloudBacklog(path)
    await reopened.open()
    third, result = await _reject_history_head(reopened)
    assert third.frame == b"three"
    assert result.removed and result.abandoned_remaining == 2
    newest = await reopened.oldest("box-a")
    assert newest is not None and newest.frame == b"next batch"
    other_box = await reopened.oldest("box-b")
    assert other_box is not None and other_box.frame == b"independent"
    token = reopened.recovery_refresh_token("box-a")
    assert token is not None and third.sequence < token < newest.sequence
    assert reopened.recovery_refresh_token("box-b") is None
    await reopened.close()

    await reopened.open()
    assert reopened.recovery_refresh_token("box-a") == token
    assert await reopened.claim_recovery_refresh("box-a", token)
    assert not await reopened.claim_recovery_refresh("box-a", token)
    assert reopened.recovery_refresh_token("box-a") is None
    assert await reopened.restore_recovery_refresh("box-a", token)
    assert not await reopened.restore_recovery_refresh("box-a", token)
    assert reopened.recovery_refresh_token("box-a") == token
    await reopened.close()

    await reopened.open()
    assert reopened.recovery_refresh_token("box-a") == token
    assert await reopened.claim_recovery_refresh("box-a", token)
    await reopened.close()


@pytest.mark.asyncio
async def test_cancelled_unsent_archive_refresh_claim_is_restored(tmp_path):
    """A closed poll cannot consume the refresh before sending it."""
    path = str(tmp_path / "backlog.db")
    store = CloudBacklog(path)
    await store.open()
    for number in range(3):
        await store.put("box-a", str(number).encode())
    for _ in range(3):
        await _reject_history_head(store)
    token = store.recovery_refresh_token("box-a")
    assert token is not None
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        claim = asyncio.create_task(store.claim_recovery_refresh("box-a", token))
        await asyncio.sleep(0)
        claim.cancel()
        writer.rollback()
        with pytest.raises(asyncio.CancelledError):
            await claim
    await store.close()
    await store.open()
    assert store.recovery_refresh_token("box-a") == token
    assert await store.claim_recovery_refresh("box-a", token)
    await store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("terminate", ["acknowledge", "discard"])
async def test_terminal_non_nack_breaks_the_replay_streak(tmp_path, terminate):
    """Intervening ACKs or non-NACK discards separate consecutive failures."""
    store = CloudBacklog(str(tmp_path / "backlog.db"))
    await store.open()
    for number in range(7):
        await store.put("box-a", str(number).encode())
    for _ in range(2):
        _, outcome = await _reject_history_head(store)
        assert outcome.abandoned_remaining is None

    intervening = await store.oldest("box-a")
    assert intervening is not None
    assert await store.reserve_attempt("box-a", intervening.sequence, 2) == 1
    assert await getattr(store, terminate)("box-a", intervening.sequence)
    for _ in range(2):
        _, outcome = await _reject_history_head(store)
        assert outcome.abandoned_remaining is None
    entry, outcome = await _reject_history_head(store)
    assert entry.frame == b"5"
    assert outcome.abandoned_remaining == 1
    assert not store.pending_for("box-a")
    await store.close()


@pytest.mark.asyncio
async def test_next_batch_does_not_inherit_nacks_and_coalesces_an_old_refresh(tmp_path):
    """Track one refresh for the newest abandoned batch, even with no suffix."""
    store = CloudBacklog(str(tmp_path / "backlog.db"))
    await store.open()
    for number in range(3):
        await store.put("box-a", str(number).encode())
    for _ in range(2):
        _, outcome = await _reject_history_head(store)
        assert outcome.abandoned_remaining is None
    for number in range(3, 7):
        await store.put("box-a", str(number).encode())
    _, outcome = await _reject_history_head(store)
    assert outcome.abandoned_remaining == 0
    older_token = store.recovery_refresh_token("box-a")
    assert older_token is not None and store.pending_for("box-a")

    for _ in range(2):
        _, outcome = await _reject_history_head(store)
        assert outcome.abandoned_remaining is None
    _, outcome = await _reject_history_head(store)
    assert outcome.abandoned_remaining == 1
    token = store.recovery_refresh_token("box-a")
    assert token is not None and token > older_token
    assert not await store.claim_recovery_refresh("box-a", older_token)
    assert not await store.claim_recovery_refresh("box-b", token)
    assert store.recovery_refresh_token("box-a") == token
    assert await store.claim_recovery_refresh("box-a", token)
    assert not await store.restore_recovery_refresh("box-a", older_token)
    assert not await store.restore_recovery_refresh("box-b", token)
    await store.close()


@pytest.mark.asyncio
async def test_batch_failure_rolls_back_head_suffix_and_refresh_together(tmp_path):
    """A failed bulk deletion leaves the exact FIFO and NACK streak intact."""
    path = str(tmp_path / "backlog.db")
    store = CloudBacklog(path)
    await store.open()
    for number in range(4):
        await store.put("box-a", str(number).encode())
    for _ in range(2):
        _, outcome = await _reject_history_head(store)
        assert outcome.abandoned_remaining is None
    third = await store.oldest("box-a")
    assert third is not None
    assert await store.reserve_attempt("box-a", third.sequence, 2) == 1
    assert await store.reserve_attempt("box-a", third.sequence, 2) == 2

    with closing(sqlite3.connect(path)) as writer:
        writer.execute("""
            CREATE TRIGGER reject_suffix BEFORE DELETE ON cloud_backlog
            WHEN OLD.frame = X'33'
            BEGIN SELECT RAISE(ABORT, 'injected suffix failure'); END
        """)
        with pytest.raises(sqlite3.IntegrityError, match="injected suffix failure"):
            await store.discard_nack("box-a", third.sequence, 3)
        assert store.recovery_refresh_token("box-a") is None
        retained = await store.oldest("box-a")
        assert retained is not None
        assert (retained.sequence, retained.attempts) == (third.sequence, 2)
        writer.execute("DROP TRIGGER reject_suffix")

    result = await store.discard_nack("box-a", third.sequence, 3)
    assert result.removed and result.abandoned_remaining == 1
    assert store.recovery_refresh_token("box-a") is not None
    assert not store.pending_for("box-a")
    await store.close()


@pytest.mark.asyncio
async def test_reserved_attempt_persists_before_return_and_duplicate_put_does_not_reset_it(tmp_path):
    """An uncertain first attempt remains spent across deduplication and restart."""
    path = str(tmp_path / "backlog.db")
    store = CloudBacklog(path)
    await store.open()
    await store.put("box-a", b"wire data\r\n")
    entry = await store.oldest("box-a")
    assert entry is not None
    assert await store.reserve_attempt("box-a", entry.sequence, 2) == 1
    with closing(sqlite3.connect(path)) as observer:
        assert observer.execute(
            "SELECT attempts FROM cloud_backlog WHERE sequence = ?", (entry.sequence,),
        ).fetchone() == (1,)
    await store.put("box-a", b"wire data\n")
    await store.close()

    reopened = CloudBacklog(path)
    await reopened.open()
    restored = await reopened.oldest("box-a")
    assert restored is not None
    assert (restored.sequence, restored.frame, restored.attempts) == (entry.sequence, entry.frame, 1)
    assert await reopened.reserve_attempt("box-a", entry.sequence, 2) == 2
    await reopened.close()

    await reopened.open()
    assert await reopened.reserve_attempt("box-a", entry.sequence, 2) is None
    last = await reopened.oldest("box-a")
    assert last is not None and last.attempts == 2
    assert reopened.pending_for("box-a")
    await reopened.close()


@pytest.mark.asyncio
async def test_reservation_is_atomic_across_store_instances_and_scoped_to_fifo_head(tmp_path):
    """Concurrent callers cannot spend a third attempt or reserve another device's row."""
    path = str(tmp_path / "backlog.db")
    store = CloudBacklog(path)
    other = CloudBacklog(path)
    await store.open()
    await store.put("box-a", b"first")
    await store.put("box-b", b"independent")
    await store.put("box-a", b"second")
    await other.open()
    first = await store.oldest("box-a")
    foreign = await store.oldest("box-b")
    assert first is not None and foreign is not None
    assert await store.reserve_attempt("box-b", first.sequence, 2) is None
    assert await store.reserve_attempt("box-a", first.sequence + 2, 2) is None
    assert await store.reserve_attempt("box-a", first.sequence, 0) is None
    reserved = await asyncio.gather(
        store.reserve_attempt("box-a", first.sequence, 2),
        other.reserve_attempt("box-a", first.sequence, 2),
        store.reserve_attempt("box-a", first.sequence, 2),
        other.reserve_attempt("box-a", first.sequence, 2),
    )
    assert sorted(value for value in reserved if value is not None) == [1, 2]
    assert reserved.count(None) == 2
    independent = await store.oldest("box-b")
    assert independent is not None and independent.attempts == 0
    await other.close()
    await store.close()


@pytest.mark.asyncio
async def test_discard_requires_exact_device_fifo_head_and_releases_next_row(tmp_path):
    """Retire an exhausted head without dropping siblings or another device."""
    store = CloudBacklog(str(tmp_path / "backlog.db"))
    await store.open()
    await store.put("box-a", b"first")
    await store.put("box-b", b"foreign")
    await store.put("box-a", b"second")
    first = await store.oldest("box-a")
    foreign = await store.oldest("box-b")
    assert first is not None and foreign is not None
    assert not await store.discard("box-a", first.sequence + 2)
    assert not await store.discard("box-b", first.sequence)
    assert await store.reserve_attempt("box-a", first.sequence, 2) == 1
    assert await store.reserve_attempt("box-a", first.sequence, 2) == 2
    assert await store.discard("box-a", first.sequence)
    assert not await store.discard("box-a", first.sequence)
    second = await store.oldest("box-a")
    assert second is not None and second.frame == b"second" and second.attempts == 0
    assert await store.oldest("box-b") == foreign
    assert store.pending_for("box-a")
    assert await store.reserve_attempt("box-a", second.sequence, 2) == 1
    assert await store.acknowledge("box-a", second.sequence)
    assert not store.pending_for("box-a") and store.pending_for("box-b")
    assert await store.discard("box-b", foreign.sequence)
    assert not store.pending
    await store.close()


@pytest.mark.asyncio
async def test_failed_attempt_update_rolls_back_without_consuming_reservation(tmp_path):
    """A failed bookkeeping transaction cannot authorize a network attempt."""
    path = str(tmp_path / "backlog.db")
    store = CloudBacklog(path)
    await store.open()
    await store.put("box-a", b"wire data")
    entry = await store.oldest("box-a")
    assert entry is not None
    with closing(sqlite3.connect(path)) as injector:
        injector.execute("""
            CREATE TRIGGER reject_attempt BEFORE UPDATE OF attempts ON cloud_backlog
            BEGIN SELECT RAISE(ABORT, 'injected attempt failure'); END
        """)
        with pytest.raises(sqlite3.IntegrityError, match="injected attempt failure"):
            await store.reserve_attempt("box-a", entry.sequence, 2)
        unchanged = await store.oldest("box-a")
        assert unchanged is not None and unchanged.attempts == 0
        assert store.pending_for("box-a")
        injector.execute("DROP TRIGGER reject_attempt")
    assert await store.reserve_attempt("box-a", entry.sequence, 2) == 1
    await store.close()


@pytest.mark.asyncio
async def test_cancelled_reservation_finishes_and_remains_spent_after_reopen(tmp_path):
    """Caller cancellation cannot release the write lock or erase an eventual commit."""
    path = str(tmp_path / "backlog.db")
    store = CloudBacklog(path)
    await store.open()
    await store.put("box-a", b"wire data")
    entry = await store.oldest("box-a")
    assert entry is not None
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        reserve = asyncio.create_task(store.reserve_attempt("box-a", entry.sequence, 2))
        await asyncio.sleep(0)
        reserve.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reserve
        writer.rollback()
    await store.close()
    await store.open()
    restored = await store.oldest("box-a")
    assert restored is not None and restored.attempts == 1
    assert await store.reserve_attempt("box-a", entry.sequence, 2) == 2
    assert await store.reserve_attempt("box-a", entry.sequence, 2) is None
    await store.close()
