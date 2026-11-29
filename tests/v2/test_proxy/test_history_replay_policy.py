"""Coverage for bounded replay of history on the Cloud worker."""
# pylint: disable=protected-access,missing-function-docstring
from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from protocol.frame import build_frame
from proxy.server import ProxyServer
from tests.v2.test_cloud_backlog_integration import (
    ACK, DEVICE, MEASUREMENT_TIME, NACK, box_connection, measurement, read_frame, running_proxy,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failed_result",
    [
        (NACK, "nack"),
        (build_frame("<Result>END</Result>").encode(), "unexpected_result"),
        (build_frame("<Result>ACK</Result><ToDo>GetAll</ToDo>").encode(), "unsupported_ack"),
        (b"<Frame><Result>ACK</Result><CRC>0</CRC></Frame>", "invalid_frame"),
        (TimeoutError(), "TimeoutError"),
        (ConnectionResetError(), "ConnectionResetError"),
    ],
)
async def test_replay_drops_head_after_two_failed_attempts(
    make_config, tmp_path, monkeypatch, caplog, failed_result,
):
    """A rejected head survives one failure and gives way to the next measurement after two."""
    failure, reason = failed_result
    config = make_config(cloud_backlog_path=str(tmp_path / "cloud.db"))
    first, second = measurement(1), measurement(2)
    upload = AsyncMock(side_effect=[failure, failure, ACK])
    monkeypatch.setattr("proxy.server.upload_history", upload)
    proxy = ProxyServer(config, device_id_provider=lambda: DEVICE)
    backlog = proxy._cloud_backlog
    await backlog.open()
    try:
        await backlog.put(DEVICE, first)
        await backlog.put(DEVICE, second)
        await proxy._replay_oldest_history(backlog, DEVICE)
        assert (await backlog.oldest(DEVICE)).frame == first
        await backlog.close()
        await backlog.open()
        await proxy._replay_oldest_history(backlog, DEVICE)
        assert (await backlog.oldest(DEVICE)).frame == second
        await proxy._replay_oldest_history(backlog, DEVICE)
        assert await backlog.oldest(DEVICE) is None
        assert [args[2] for args, _ in upload.await_args_list] == [first, first, second]
        assert f"reason={reason}" in caplog.text
        assert "discarded" in caplog.text
    finally:
        await backlog.close()


@pytest.mark.asyncio
async def test_restart_after_second_reservation_cannot_send_a_third_attempt(
    make_config, tmp_path, monkeypatch,
):
    """A stop during the second transmission cannot restart its attempt budget."""
    config = make_config(cloud_backlog_path=str(tmp_path / "cloud.db"))
    upload = AsyncMock(side_effect=[NACK, asyncio.CancelledError()])
    monkeypatch.setattr("proxy.server.upload_history", upload)
    proxy = ProxyServer(config, device_id_provider=lambda: DEVICE)
    backlog = proxy._cloud_backlog
    await backlog.open()
    try:
        await backlog.put(DEVICE, measurement(1))
        await proxy._replay_oldest_history(backlog, DEVICE)
        with pytest.raises(asyncio.CancelledError):
            await proxy._replay_oldest_history(backlog, DEVICE)
        assert await backlog.oldest(DEVICE) is not None
        await backlog.close()
        await backlog.open()
        await proxy._replay_oldest_history(backlog, DEVICE)
        assert await backlog.oldest(DEVICE) is None
        assert upload.await_count == 2
    finally:
        await backlog.close()


@pytest.mark.asyncio
async def test_replay_worker_advances_past_permanently_rejected_head(make_config, tmp_path, monkeypatch):
    """Exercise the real worker and sockets from offline storage through replay."""
    first, second = measurement(1), measurement(2)
    received = asyncio.Queue()

    async def upstream(reader, writer):
        try:
            frame = await read_frame(reader)
            await received.put(frame)
            writer.write(NACK if frame == first else ACK)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    monkeypatch.setattr("proxy.server.resolve_a_record", lambda *_: "127.0.0.1")
    monkeypatch.setattr("proxy.server.CLOUD_REPLAY_INTERVAL_S", 0.02)
    async with await asyncio.start_server(upstream, "127.0.0.1", 0) as cloud:
        config = make_config(
            proxy_mode="offline", cloud_port=cloud.sockets[0].getsockname()[1],
            cloud_backlog_path=str(tmp_path / "cloud.db"),
        )
        async with running_proxy(config) as (proxy, port):
            async with box_connection(port) as (reader, writer):
                writer.write(first + second)
                await writer.drain()
                assert await read_frame(reader) == ACK
                assert await read_frame(reader) == ACK
            assert await proxy.apply_configured_mode("online")
            assert await asyncio.wait_for(received.get(), 2) == first
            assert await asyncio.wait_for(received.get(), 2) == first
            assert await asyncio.wait_for(received.get(), 2) == second
            async with asyncio.timeout(2):
                while proxy._cloud_backlog.pending:
                    await asyncio.sleep(0.01)
            assert received.empty()


@pytest.mark.asyncio
async def test_expired_heads_are_discarded_before_replay(make_config, tmp_path, monkeypatch):
    old = MEASUREMENT_TIME - timedelta(hours=4)
    current = measurement(3)
    upload = AsyncMock(return_value=ACK)
    monkeypatch.setattr("proxy.server.upload_history", upload)
    config = make_config(cloud_backlog_path=str(tmp_path / "cloud.db"))
    proxy = ProxyServer(config, device_id_provider=lambda: DEVICE)
    backlog = proxy._cloud_backlog
    await backlog.open()
    try:
        await backlog.put(DEVICE, measurement(1, measured_at=old))
        await backlog.put(DEVICE, measurement(2, measured_at=old))
        await backlog.put(DEVICE, current)
        await proxy._replay_oldest_history(backlog, DEVICE)
        assert [args[2] for args, _ in upload.await_args_list] == [current]
        assert await backlog.oldest(DEVICE) is None
    finally:
        await backlog.close()


@pytest.mark.asyncio
async def test_three_explicit_nacks_stop_the_batch_but_not_a_new_batch(make_config, tmp_path, monkeypatch):
    old_batch = [measurement(i) for i in range(1, 6)]
    newest = measurement(6)
    upload = AsyncMock(side_effect=[NACK] * 6 + [ACK])
    monkeypatch.setattr("proxy.server.upload_history", upload)
    config = make_config(cloud_backlog_path=str(tmp_path / "cloud.db"))
    proxy = ProxyServer(config, device_id_provider=lambda: DEVICE)
    backlog = proxy._cloud_backlog
    await backlog.open()
    try:
        for frame in old_batch:
            await backlog.put(DEVICE, frame)
        await proxy._replay_oldest_history(backlog, DEVICE)
        await backlog.put(DEVICE, newest)
        for _ in range(5):
            await proxy._replay_oldest_history(backlog, DEVICE)
        assert (await backlog.oldest(DEVICE)).frame == newest
        assert [args[2] for args, _ in upload.await_args_list] == [row for row in old_batch[:3] for _ in range(2)]
        await proxy._replay_oldest_history(backlog, DEVICE)
        assert await backlog.oldest(DEVICE) is None
    finally:
        await backlog.close()
