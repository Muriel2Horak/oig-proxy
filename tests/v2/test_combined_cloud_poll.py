"""Exercise combined native poll and telemetry on a live proxy connection."""
# pylint: disable=protected-access,missing-function-docstring
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import time
from types import SimpleNamespace

import pytest

from protocol.frame import build_frame
from protocol.frames import build_getactual_frame
from protocol.ver_profile import native_frame_fields
from tests.v2.test_integration import FIRMWARE, MODEL, POLL, TEST_BOX, _live_box, _qualified_transport
from tests.v2.test_wire_profile_qualification import native
from twin import delivery as delivery_module


pytestmark = [pytest.mark.asyncio, pytest.mark.enable_socket]

_END = b"<Frame><Result>END</Result><CRC>34500</CRC></Frame>\r\n"
_ACK = build_frame("<Result>ACK</Result>").encode()
_WEATHER = build_frame("<Result>Weather</Result><Humidity>60</Humidity>").encode()
_SETTING = native(
    f"<TblName>tbl_batt_prms</TblName><ID_Device>{TEST_BOX}</ID_Device>"
    "<TblItem>BAT_MIN</TblItem><NewValue>20</NewValue><Reason>Setting</Reason>", MODEL,
)


def _combined_poll(result, clock, *, table_device=TEST_BOX):
    clock.now = time.time()
    stamp = clock.stamp()
    metadata = {
        "IsNewSet": "<Lat>17</Lat>",
        "IsNewFW": f"<Fw>{FIRMWARE}</Fw><Up>0</Up>",
        "IsNewWeather": "<Geobaseid>3067696</Geobaseid><LoadedOn>0</LoadedOn>",
    }
    return native(
        f"<Result>{result}</Result><ID_Device>{TEST_BOX}</ID_Device>{metadata[result]}"
        f"<TblName>tbl_actual</TblName><ID_Set>13800002</ID_Set><DT>{stamp}</DT>"
        f"<Reason>Table</Reason><ID_Device>{table_device}</ID_Device><BAT_C>83</BAT_C>", MODEL,
    )


def _later_table(clock):
    return native(
        f"<TblName>tbl_batt_prms</TblName><ID_Device>{TEST_BOX}</ID_Device>"
        f"<ID_Set>13800003</ID_Set><DT>{clock.stamp()}</DT>"
        "<Reason>Table</Reason><BAT_MIN>21</BAT_MIN>", MODEL,
    )


@asynccontextmanager
async def _wire_pair(make_config, *, receipt_timeout=60.0):
    connections = asyncio.Queue()

    def accept(reader, writer):
        connections.put_nowait((reader, writer))

    async with await asyncio.start_server(accept, "127.0.0.1", 0) as vendor:
        config = make_config(proxy_mode="hybrid", cloud_port=vendor.sockets[0].getsockname()[1])
        proxy, delivery, queue, clock = _qualified_transport(config, timeout=receipt_timeout)
        listener = await asyncio.start_server(proxy._handle_box_connection, "127.0.0.1", 0)
        async with listener:
            try:
                async with _live_box(listener.sockets[0].getsockname()[1]) as box:
                    cloud = await asyncio.wait_for(connections.get(), 2)
                    try:
                        yield box, cloud, delivery, queue, clock
                    finally:
                        cloud[1].close()
                        await cloud[1].wait_closed()
            finally:
                await proxy.stop()
                while not connections.empty():
                    _, additional_cloud = connections.get_nowait()
                    additional_cloud.close()
                    await additional_cloud.wait_closed()


async def _write(writer, data):
    writer.write(data)
    await writer.drain()


async def _read_exactly(reader, expected):
    assert await asyncio.wait_for(reader.readexactly(len(expected)), 2) == expected


def _queue_mode(queue):
    pending = queue.enqueue("tbl_box_prms", "MODE", 3, device_id=TEST_BOX, require_profile=True)
    assert pending is not None
    return pending


async def _accept_local_setting(box, response, *, key="MODE", value="3"):
    reader, writer = box
    setting = await asyncio.wait_for(reader.readuntil(b"</Frame>\r\n"), 2)
    fields = native_frame_fields(setting)
    assert fields is not None
    identity = fields.get("Reason"), fields.get("TblItem"), fields.get("NewValue")
    assert identity == (
        "Setting", key, value,
    ), "An exclusive Cloud END must open the combined poll's local Setting slot"
    await _write(writer, native(
        f"<Result>ACK</Result><Reason>Setting</Reason><ID_Set>{fields['ID_Set']}</ID_Set>", MODEL,
    ))
    await _read_exactly(reader, response)


@pytest.mark.parametrize(("result", "end"), [
    pytest.param("IsNewFW", _END, id="firmware"),
    pytest.param("IsNewWeather", _END.rstrip(b"\r\n"), id="weather-without-crlf"),
    pytest.param("IsNewSet", _END, id="setting"),
])
async def test_combined_poll_preserves_live_cloud_flow_after_a_local_setting(
    make_config, result, end,
):
    async with _wire_pair(make_config) as (box, cloud, delivery, queue, clock):
        _queue_mode(queue)
        combined = _combined_poll(result, clock)
        await _write(box[1], combined[:29])
        await _write(box[1], combined[29:])
        await _read_exactly(cloud[0], combined)
        await _write(cloud[1], end)

        await _accept_local_setting(box, end)

        following = _later_table(clock)
        await _write(box[1], following)
        # A leaked local Setting receipt would precede this table on the Cloud stream.
        await _read_exactly(cloud[0], following)
        await _write(cloud[1], _ACK)
        await _read_exactly(box[0], _ACK)
        assert delivery.inflight() is None and queue.size() == 0


async def test_combined_poll_cloud_fin_does_not_close_the_box_before_its_setting_ack(make_config):
    async with _wire_pair(make_config) as (box, cloud, delivery, queue, clock):
        _queue_mode(queue)
        combined = _combined_poll("IsNewFW", clock)
        await _write(box[1], combined)
        await _read_exactly(cloud[0], combined)
        await _write(cloud[1], _END)
        cloud[1].write_eof()

        await _accept_local_setting(box, _END)

        assert await asyncio.wait_for(box[0].read(), 2) == b""
        assert await asyncio.wait_for(cloud[0].read(), 2) == b""
        assert delivery.inflight() is None and queue.size() == 0


async def test_combined_poll_event_before_same_second_ack_keeps_receipt_local(make_config):
    async with _wire_pair(make_config, receipt_timeout=1.0) as (box, cloud, _, queue, clock):
        _queue_mode(queue)
        combined = _combined_poll("IsNewFW", clock)
        await _write(box[1], combined)
        await _read_exactly(cloud[0], combined)
        await _write(cloud[1], _END)

        setting = await asyncio.wait_for(box[0].readuntil(b"</Frame>\r\n"), 2)
        fields = native_frame_fields(setting)
        assert fields is not None and fields.get("Reason") == "Setting"
        stamp = fields["DT"]
        event = native(
            f"<TblName>tbl_events</TblName><ID_Device>{TEST_BOX}</ID_Device>"
            f"<ID_Set>13801000</ID_Set><DT>{stamp}</DT><Reason>Table</Reason><Type>Setting</Type>"
            "<Content>Remotely : tbl_box_prms / MODE: [0]->[3]</Content>", MODEL,
        )
        await _write(box[1], event)
        await _read_exactly(cloud[0], event)
        assert queue.size() == 0

        receipt = native(f"<Result>ACK</Result><Rdt>{stamp}</Rdt><Reason>Setting</Reason>", MODEL)
        following = _later_table(clock)
        await _write(box[1], receipt + following)

        # Only the following table belongs to Cloud. The local receipt releases its original END.
        await _read_exactly(cloud[0], following)
        await _read_exactly(box[0], _END)


async def test_combined_firmware_poll_can_deliver_bat_ac_after_a_split_end(make_config):
    async with _wire_pair(make_config) as (box, cloud, delivery, queue, clock):
        queued = queue.enqueue("tbl_box_prms", "BAT_AC", 50, device_id=TEST_BOX, require_profile=True)
        assert queued is not None
        combined = _combined_poll("IsNewFW", clock)
        await _write(box[1], combined)
        await _read_exactly(cloud[0], combined)
        await _write(cloud[1], _END[:23])
        await _write(cloud[1], _END[23:-1])
        await _write(cloud[1], _END[-1:])
        await _accept_local_setting(box, _END, key="BAT_AC", value="50")
        assert delivery.inflight() is None and queue.size() == 0


async def test_second_box_request_invalidates_the_pending_combined_slot(make_config):
    async with _wire_pair(make_config) as (box, cloud, delivery, queue, clock):
        pending = _queue_mode(queue)
        combined = _combined_poll("IsNewFW", clock)
        await _write(box[1], combined)
        await _read_exactly(cloud[0], combined)

        following = _later_table(clock)
        await _write(box[1], following)
        await _read_exactly(cloud[0], following)
        await _write(cloud[1], _END)
        await _read_exactly(box[0], _END)
        assert delivery.inflight() is None
        assert queue.get_pending(device_id=TEST_BOX, unsent_only=True) == [pending]


async def test_combined_local_receipt_timeout_closes_uncertain_exchange(make_config):
    async with _wire_pair(make_config, receipt_timeout=0.15) as (box, cloud, delivery, queue, clock):
        _queue_mode(queue)
        combined = _combined_poll("IsNewFW", clock)
        await _write(box[1], combined)
        await _read_exactly(cloud[0], combined)
        await _write(cloud[1], _END)

        setting = await asyncio.wait_for(box[0].readuntil(b"</Frame>\r\n"), 2)
        assert b"<Reason>Setting</Reason>" in setting
        assert await asyncio.wait_for(box[0].read(), 2) == b""
        assert await asyncio.wait_for(cloud[0].read(), 2) == b""
        assert delivery.inflight() is None


@pytest.mark.parametrize("reply_kind", [
    "clock",
    "weather",
    "setting",
    "corrupt",
    "concatenated",
    "other_request",
    "conflicting_identity",
])
async def test_nonexclusive_combined_poll_replies_preserve_pending_setting(make_config, reply_kind):
    async with _wire_pair(make_config) as (box, cloud, delivery, queue, clock):
        pending = _queue_mode(queue)
        result = "IsNewSet" if reply_kind == "clock" else "IsNewFW"
        table_device = "54321" if reply_kind == "conflicting_identity" else TEST_BOX
        combined = _combined_poll(result, clock, table_device=table_device)
        upstream = combined + _later_table(clock) if reply_kind == "other_request" else combined
        await _write(box[1], upstream)
        await _read_exactly(cloud[0], upstream)
        clock_fields = f"<Time>{clock.stamp()}</Time><UTCTime>{clock.stamp(utc=True)}</UTCTime>"
        replies = {
            "clock": build_frame(f"<Result>END</Result>{clock_fields}").encode(),
            "weather": _WEATHER,
            "setting": _SETTING,
            "corrupt": _END.replace(b"34500", b"34501"),
            "concatenated": _END + _WEATHER,
            "other_request": _END,
            "conflicting_identity": _END,
        }
        await _write(cloud[1], replies[reply_kind])
        await _read_exactly(box[0], replies[reply_kind])
        expected_cloud = ("tbl_batt_prms", "BAT_MIN") if reply_kind == "setting" else None
        assert delivery.inflight() == expected_cloud
        assert queue.get_pending(device_id=TEST_BOX, unsent_only=True) == [pending]


@pytest.mark.parametrize("split", [False, True])
async def test_quarantined_session_finishes_clean_poll_before_renewal(make_config, monkeypatch, split):
    async with _wire_pair(make_config) as (box, cloud, delivery, _, _):
        monkeypatch.setattr(delivery, "can_renew_local_session", lambda *_: True, raising=False)
        await _write(box[1], POLL)
        await _read_exactly(cloud[0], POLL)
        if split:
            await _write(cloud[1], _END[:-1])
            await _read_exactly(box[0], _END[:-1])
            await _write(cloud[1], _END[-1:])
            await _read_exactly(box[0], _END[-1:])
        else:
            await _write(cloud[1], _END)
            await _read_exactly(box[0], _END)
        assert await asyncio.wait_for(box[0].read(), 0.5) == b""
        assert await asyncio.wait_for(cloud[0].read(), 0.5) == b""


@pytest.mark.parametrize("reason", [
    "other_pending_frame", "combined_reply", "empty_queue", "local_getactual", "new_box_frame", "invalid_end",
])
async def test_quarantined_session_preserves_unsettled_exchange(make_config, monkeypatch, reason):
    def config(**options):
        return make_config(local_getactual_enabled=reason == "local_getactual", **options)

    async with _wire_pair(config) as (box, cloud, delivery, _, clock):
        eligible = True
        monkeypatch.setattr(delivery, "can_renew_local_session", lambda *_: eligible, raising=False)
        if reason == "local_getactual":
            await _read_exactly(box[0], build_getactual_frame())
        if reason == "other_pending_frame":
            table = _later_table(clock)
            await _write(box[1], table)
            await _read_exactly(cloud[0], table)
        await _write(box[1], POLL)
        await _read_exactly(cloud[0], POLL)
        if reason == "new_box_frame":
            later = _later_table(clock)
            await _write(box[1], later)
            await _read_exactly(cloud[0], later)
        eligible = reason != "empty_queue"
        response = {
            "combined_reply": _END + _WEATHER,
            "invalid_end": _END.replace(b"34500", b"34501"),
        }.get(reason, _END)
        await _write(cloud[1], response)
        await _read_exactly(box[0], response)
        table = _later_table(clock)
        await _write(box[1], table)
        await _read_exactly(cloud[0], table)


async def test_two_terminal_attempts_leave_new_command_for_a_fresh_socket(make_config, monkeypatch):
    async with _wire_pair(make_config, receipt_timeout=30.0) as (box, cloud, delivery, queue, _):
        clocks = SimpleNamespace(monotonic=time.monotonic(), wire=int(time.time()) - 9)
        monkeypatch.setattr(delivery_module, "time", SimpleNamespace(
            time=time.time, monotonic=lambda: clocks.monotonic,
        ))
        monkeypatch.setattr(delivery, "_allocate_id_set", lambda _state, _epoch: clocks.wire)
        _queue_mode(queue)
        for marker in (0, 1):
            poll = native(f"<Result>IsNewSet</Result><ID_Device>{TEST_BOX}</ID_Device><Lat>{marker}</Lat>", MODEL)
            await _write(box[1], poll)
            old_wire = await asyncio.wait_for(box[0].readuntil(b"</Frame>\r\n"), 2)
            assert native_frame_fields(old_wire)["NewValue"] == "3"
            clocks.monotonic += 30
            clocks.wire += 3
            delivery.poll_timeouts()
        assert queue.size() == 0

        pending = queue.enqueue("tbl_box_prms", "MODE", 0, device_id=TEST_BOX, require_profile=True)
        assert pending is not None
        await _write(box[1], POLL)
        await _read_exactly(cloud[0], POLL)
        await _write(cloud[1], _END)
        await _read_exactly(box[0], _END)
        assert await asyncio.wait_for(box[0].read(), 0.5) == b""
        assert queue.get_pending(device_id=TEST_BOX, unsent_only=True) == [pending]

        port = box[1].get_extra_info("peername")[1]
        async with _live_box(port) as fresh:
            await _write(fresh[1], POLL)
            new_wire = await asyncio.wait_for(fresh[0].readuntil(b"</Frame>\r\n"), 2)
            assert native_frame_fields(new_wire)["NewValue"] == "0"
