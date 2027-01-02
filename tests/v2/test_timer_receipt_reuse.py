"""Replay local CRC-only BOX exchanges on one online socket without network I/O."""

# pylint: disable=protected-access
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from parameter_refresh import ParameterReadbackRefresh
from protocol.frames import build_frame
from protocol.ver_profile import native_frame_fields
from proxy import server as server_module
from proxy.server import ProxyServer
from twin import delivery as delivery_module
from twin.delivery import TwinDelivery
from twin.state import TwinQueue
from tests.v2.test_archive_enrollment import BASE, BOX, OTHER_BOX, setting
from tests.v2.test_integration import SETTING_POLL_RESULTS, _send_poll
from tests.v2.test_plain_live import _TIMER_ACK, _exchange, _live_box


pytestmark = pytest.mark.asyncio
_SESSION = "online-box"
_OTHER = "parallel-cloud"
_TIMER = build_frame(_TIMER_ACK).encode()
_MODE = ("tbl_box_prms", "MODE", 1)
_MINIMUM = ("tbl_batt_prms", "BAT_MIN", 25)
_RETURN = ("tbl_box_prms", "MODE", 0)


def _poll(marker, kind="IsNewSet"):
    header = {
        "IsNewSet": f"<Lat>{marker}</Lat>",
        "IsNewFW": "<Fw>v.3.25.43.1219</Fw><Up>0</Up>",
        "IsNewWeather": "<Geobaseid>100</Geobaseid><LoadedOn>2026-11-05</LoadedOn>",
    }[kind]
    return build_frame(f"<Result>{kind}</Result><ID_Device>{BOX}</ID_Device>{header}").encode()


def _event(frame, counter, *, fault=None):
    table, key, value = (frame[tag] for tag in ("TblName", "TblItem", "NewValue"))
    previous = "20" if key == "BAT_MIN" else "0"
    device = OTHER_BOX if fault == "foreign_device" else BOX
    stamp = datetime.strptime(frame["DT"], "%d.%m.%Y %H:%M:%S")
    stamp -= timedelta(seconds=120 if fault == "stale" else 1)
    content = f"Remotely : {table} / {key}: [{previous}]-&gt;[{value}]"
    content = {
        "wrong_value": content.replace(f"[{value}]", "[3]"),
        "wrong_key": content.replace("MODE", "SA"),
        "extra_text": content + " (pending)",
        "not_remote": content.replace("Remotely", "Input"),
        "unchanged": content.replace(f"[{previous}]", f"[{value}]"),
    }.get(fault, content)
    raw = build_frame(
        f"<TblName>tbl_events</TblName><Reason>Table</Reason><ID_Device>{device}</ID_Device>"
        f"<ID_Set>{counter}</ID_Set><DT>{stamp:%d.%m.%Y %H:%M:%S}</DT>"
        f"<Type>Setting</Type><Confirm>NoNeed</Confirm><Content>{content}</Content>"
    ).encode()
    return raw.replace(b"NoNeed", b"NoNeEd") if fault == "bad_crc" else raw


class _Transport:
    """Keep the real proxy, delivery state and recorded wire output together."""

    def __init__(self, config, writer, clock, profiles):
        self.clock = clock
        self.writer = writer
        self.results = []
        self.queue = TwinQueue(clock=clock)
        delivery = TwinDelivery(self.queue, None, on_result=self.results.append)
        delivery._profiles = profiles
        delivery.observe_msg_id(101, BOX)
        self.proxy = ProxyServer(config, twin_delivery=delivery, device_id_provider=lambda: BOX)

    async def receive(self, raw, *, after=1, session=_SESSION):
        """Feed one real frame into the same server poll loop."""
        self.clock.step(after)
        return await _send_poll(self.proxy, self.writer, session_id=session, poll=raw)

    def enqueue(self, target):
        """Admit only after the actual BOX profile is ready."""
        request = self.queue.enqueue(*target, device_id=BOX, require_profile=True)
        assert request is not None
        return request

    async def expect_write(self, poll, target, *, after=5):
        """Observe a Setting replacing exactly one poll."""
        count = len(self.writer.written)
        cloud = await self.receive(poll, after=after)
        assert len(self.writer.written) == count + 1
        cloud.write.assert_not_called()
        fields = native_frame_fields(self.writer.written[-1])
        assert fields is not None and fields["ID_Device"] == BOX
        assert (fields["TblName"], fields["TblItem"], int(fields["NewValue"])) == target
        return fields

    async def first_write(self):
        """Establish same-socket timing and an inbound counter before the local command."""
        baseline = build_frame(
            f"<TblName>tbl_actual</TblName><ID_Set>1300000</ID_Set><DT>{self.clock.stamp()}</DT>"
            f"<Reason>Table</Reason><ID_Device>{BOX}</ID_Device><LOAD>1000</LOAD>"
        )
        await self.receive(baseline.encode())
        self.enqueue(_MODE)
        return await self.expect_write(_poll(1), _MODE)

    def outcomes(self):
        """Read only terminal local results, independent of the cloud audit."""
        return [(r["key"], r["result"]) for r in self.results if r["source"] == "local"]


@pytest.fixture(name="transport")
def _transport(make_config, dummy_writer_factory, monkeypatch):
    profiles, clock = _live_box()
    _exchange(profiles, clock, 100)
    _exchange(profiles, clock, 101)
    assert profiles.status(BOX).plain and profiles.status(BOX).reason == "ready"

    class FrozenDatetime(datetime):
        """Use a deterministic UTC wall clock for the production counter allocator."""

        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(clock(), tz)

    clocks = SimpleNamespace(monotonic=clock, time=clock)
    monkeypatch.setattr(delivery_module, "time", clocks)
    monkeypatch.setattr(delivery_module, "datetime", FrozenDatetime)
    monkeypatch.setattr(server_module, "time", clocks)
    config = make_config(control_mqtt_enabled=True)
    return _Transport(config, dummy_writer_factory(), clock, profiles)


@pytest.mark.parametrize("kind", SETTING_POLL_RESULTS)
async def test_two_paired_timer_receipts_allow_a_third_command(transport, kind):
    """Each distinct poll may carry one command after its predecessor has exact evidence."""
    first = await transport.first_write()
    transport.enqueue(_MINIMUM)
    await transport.receive(_TIMER, after=3)
    first_event = _event(first, 1300001)
    await transport.receive(first_event)
    assert transport.outcomes() == [("MODE", "ack")]
    second = await transport.expect_write(_poll(2, kind), _MINIMUM)
    assert int(second["ID"]) > int(first["ID"])
    assert int(second["ID_Set"]) > int(first["ID_Set"])
    transport.enqueue(_RETURN)
    await transport.receive(_TIMER, after=3)
    assert transport.outcomes() == [("MODE", "ack")]
    assert transport.proxy.twin_delivery.inflight() == _MINIMUM[:2]
    await transport.receive(_event(second, 1300002))
    assert transport.outcomes() == [("MODE", "ack"), ("BAT_MIN", "ack")]
    third = await transport.expect_write(_poll(3), _RETURN)
    assert int(third["ID"]) > int(second["ID"])
    assert int(third["ID_Set"]) > int(second["ID_Set"])


@pytest.mark.parametrize("fault", [
    "ack_only", "event_only", "foreign_device", "foreign_session", "wrong_value", "wrong_key",
    "extra_text", "unchanged", "not_remote", "bad_crc", "stale", "old_counter",
])
async def test_incomplete_or_unrelated_evidence_keeps_next_request_queued(transport, fault):
    """Preserve the original terminal result while keeping the socket fenced."""
    first = await transport.first_write()
    pending = transport.enqueue(_MINIMUM)
    if fault != "event_only":
        await transport.receive(_TIMER, after=3)
    if fault != "ack_only":
        counter = 1300000 if fault == "old_counter" else 1300001
        session = _OTHER if fault == "foreign_session" else _SESSION
        await transport.receive(_event(first, counter, fault=fault), after=3, session=session)
    assert transport.outcomes() == [("MODE", "ack")]
    await transport.receive(_poll(2), after=7)
    assert len(transport.writer.written) == 1
    assert transport.queue.get_pending(device_id=BOX) == [pending]


async def test_duplicate_timer_without_new_change_cannot_acknowledge_following_write(transport):
    """A later copy of the preceding ACK and event is not evidence for the next command."""
    first = await transport.first_write()
    await transport.receive(_TIMER, after=3)
    event = _event(first, 1300001)
    await transport.receive(event)
    transport.enqueue(_MINIMUM)
    await transport.expect_write(_poll(2), _MINIMUM)
    await transport.receive(_TIMER, after=3)
    await transport.receive(event)
    await transport.receive(_TIMER)
    assert transport.outcomes() == [("MODE", "ack")]
    assert transport.proxy.twin_delivery.inflight() == _MINIMUM[:2]
    transport.enqueue(_RETURN)
    await transport.receive(_poll(3), after=6)
    assert len(transport.writer.written) == 2


async def test_parallel_cloud_setting_prevents_timer_promotion(transport):
    """A competing command stays disqualifying after its own exchange has finished."""
    await transport.receive(_poll(0), session=_OTHER)
    first = await transport.first_write()
    await transport.receive(_TIMER, after=3)
    second = int(transport.clock.now - BASE.timestamp())
    cloud = setting(second, msg_id=110).encode()
    transport.proxy._observe_cloud_frame(cloud, None, _OTHER, 5)
    assert transport.proxy.twin_delivery.is_cloud_inflight(BOX)
    nack = build_frame("<Result>NACK</Result><Reason>Setting</Reason>").encode()
    await transport.receive(nack, session=_OTHER)
    assert not transport.proxy.twin_delivery.is_cloud_inflight(BOX)
    await transport.receive(_event(first, 1300001))
    pending = transport.enqueue(_MINIMUM)
    await transport.receive(_poll(2), after=8)
    assert len(transport.writer.written) == 1
    assert transport.queue.get_pending(device_id=BOX) == [pending]


async def test_unpaired_timer_still_allows_one_due_readback(transport):
    """Keep automatic SA available while preventing late anonymous ACKs from settling it."""
    trigger = ("tbl_box_prms", "SA", 1)
    proxy = transport.proxy
    proxy._request_readback = lambda: transport.enqueue(trigger)
    proxy._readback = ParameterReadbackRefresh(clock=transport.clock, wall_clock=transport.clock)
    await transport.first_write()
    await transport.receive(_TIMER, after=3)
    await transport.receive(_poll(1), after=59)
    assert len(transport.writer.written) == 1
    readback = await transport.expect_write(_poll(1), trigger, after=1)
    await transport.receive(_TIMER)
    assert transport.outcomes() == [("MODE", "ack")]
    assert proxy.twin_delivery.inflight() == trigger[:2]
    echoed = build_frame(
        f'<Result>ACK</Result><Reason>Setting</Reason><ID>{readback["ID"]}</ID>'
    )
    await transport.receive(echoed.encode())
    assert transport.outcomes() == [("MODE", "ack"), ("SA", "ack")]
    assert proxy.twin_delivery.inflight() is None


async def test_timer_does_not_confirm_a_replay_or_release_its_fence(transport):
    """A delayed timer can belong to either attempt of the same requested change."""
    first = await transport.first_write()
    await transport.receive(_poll(2), after=29)
    assert len(transport.writer.written) == 1
    retry = await transport.expect_write(_poll(3), _MODE, after=2)
    assert retry["ID"] != first["ID"]
    await transport.receive(_TIMER, after=3)
    assert not transport.outcomes()
    assert transport.proxy.twin_delivery.inflight() == _MODE[:2]
    await transport.receive(_event(retry, 1300001))
    pending = transport.enqueue(_MINIMUM)
    await transport.receive(_poll(4), after=8)
    assert len(transport.writer.written) == 2
    assert transport.queue.get_pending(device_id=BOX, unsent_only=True) == [pending]


def _start(frame, counter, *, text="HG II Start (Load:350W)", lag=1):
    stamp = datetime.strptime(frame["DT"], "%d.%m.%Y %H:%M:%S") - timedelta(seconds=lag)
    return build_frame(
        f"<TblName>tbl_events</TblName><Reason>Table</Reason><ID_Device>{BOX}</ID_Device>"
        f"<ID_Set>{counter}</ID_Set><DT>{stamp:%Y-%m-%d %H:%M:%S}</DT>"
        f"<Type>Factory</Type><Content>{text}</Content>"
    ).encode()


async def _follow_up(transport, target):
    first = await transport.first_write()
    await transport.receive(_TIMER, after=3)
    await transport.receive(_start(first, 1300001))
    transport.enqueue(target)
    return await transport.expect_write(_poll(2), target)


async def test_mode_start_pairs_with_timer_on_both_commands(transport):
    """HG Start can confirm a matching mode without a separate parameter event."""
    second = await _follow_up(transport, _RETURN)
    await transport.receive(_TIMER, after=3)
    assert transport.outcomes() == [("MODE", "ack")]
    await transport.receive(_start(second, 1300002, text="HG I Start", lag=0))
    assert transport.outcomes() == [("MODE", "ack"), ("MODE", "ack")]
    assert transport.results[-1]["evidence"] == "mode_start"
    transport.enqueue(_MINIMUM)
    await transport.expect_write(_poll(3), _MINIMUM)


@pytest.mark.parametrize("fault", ["wrong_mode", "other_socket", "stale", "no_start", "old_counter", "no_ack"])
async def test_mode_start_rejects_unpaired_follow_up(transport, fault):
    """An unrelated HG message must not complete the second write."""
    second = await _follow_up(transport, _RETURN)
    if fault != "no_ack":
        await transport.receive(_TIMER, after=3)
    text = {"wrong_mode": "HG II Start", "no_start": "HG I (Load:350W)"}.get(fault, "HG I Start")
    event = _start(second, 1300001 if fault == "old_counter" else 1300002,
                   text=text, lag=100 if fault == "stale" else 0)
    await transport.receive(event, session=_OTHER if fault == "other_socket" else _SESSION)
    assert transport.outcomes() == [("MODE", "ack")]
    assert transport.proxy.twin_delivery.inflight() == _MODE[:2]


@pytest.mark.parametrize("fault", ["unchanged", "extra_text", "old_counter", "missing_ack", "mode_instead"])
async def test_second_write_needs_its_own_exact_evidence(transport, fault):
    """The ordinary event parser must not undo the stricter anonymous receipt check."""
    second = await _follow_up(transport, _MINIMUM)
    if fault != "missing_ack":
        await transport.receive(_TIMER, after=3)
    if fault == "old_counter":
        stamp = datetime.strptime(second["DT"], "%d.%m.%Y %H:%M:%S") + timedelta(seconds=2)
        second["DT"] = stamp.strftime("%d.%m.%Y %H:%M:%S")
    event = _event(second, 1300000 if fault == "old_counter" else 1300002, fault=fault)
    await transport.receive(_start(second, 1300002) if fault == "mode_instead" else event)
    assert transport.outcomes() == [("MODE", "ack")]
    assert transport.proxy.twin_delivery.inflight() == _MINIMUM[:2]


async def test_timer_event_can_share_a_new_counter_with_an_unrelated_table(transport):
    """The counter must advance past the pre-wire baseline, even when the BOX groups tables."""
    first = await transport.first_write()
    await transport.receive(_TIMER, after=3)
    stamp = datetime.strptime(first["DT"], "%d.%m.%Y %H:%M:%S") - timedelta(seconds=1)
    table = build_frame(
        f"<TblName>tbl_actual</TblName><ID_Set>1300001</ID_Set><DT>{stamp.isoformat()}</DT>"
        f"<Reason>Table</Reason><ID_Device>{BOX}</ID_Device><LOAD>345</LOAD>"
    ).encode()
    await transport.receive(table)
    await transport.receive(_event(first, 1300001))
    transport.enqueue(_MINIMUM)
    await transport.expect_write(_poll(2), _MINIMUM)


async def test_lcd_change_cannot_authorize_mode_start(transport):
    """An explicit change on the display explains the following matching HG event."""
    first = await transport.first_write()
    await transport.receive(_TIMER, after=3)
    lcd = build_frame(
        f"<TblName>tbl_events</TblName><Reason>Table</Reason><ID_Device>{BOX}</ID_Device>"
        f"<ID_Set>1300001</ID_Set><DT>{first['DT']}</DT><Type>Change</Type>"
        "<Content>Input : tbl_box_prms / MODE: [0]-&gt;[1]</Content>"
    ).encode()
    await transport.receive(lcd)
    await transport.receive(_start(first, 1300002, lag=0))
    transport.enqueue(_MINIMUM)
    await transport.receive(_poll(2), after=6)
    assert len(transport.writer.written) == 1


@pytest.mark.parametrize("expire_first", [False, True])
async def test_delayed_event_after_timely_timer_prevents_unsent_retry(transport, expire_first):
    """A fresh event may still cancel an unsent retry once the ACK deadline passes."""
    second = await _follow_up(transport, _MINIMUM)
    await transport.receive(_TIMER, after=3)
    transport.clock.step(30)
    if expire_first:
        transport.proxy.twin_delivery.poll_timeouts()
    await transport.receive(_event(second, 1300002))
    assert transport.outcomes() == [("MODE", "ack"), ("BAT_MIN", "ack")]
    transport.enqueue(_RETURN)
    await transport.expect_write(_poll(3), _RETURN)


async def test_prior_duplicate_does_not_consume_the_follow_up_timer(transport):
    """Ignore retransmitted evidence while waiting for the actual second event."""
    first = await transport.first_write()
    await transport.receive(_TIMER, after=3)
    event = _event(first, 1300001)
    await transport.receive(event)
    transport.enqueue(_MINIMUM)
    second = await transport.expect_write(_poll(2), _MINIMUM)
    await transport.receive(_TIMER, after=3)
    await transport.receive(event)
    await transport.receive(_event(second, 1300002))
    assert transport.outcomes() == [("MODE", "ack"), ("BAT_MIN", "ack")]
    transport.enqueue(_RETURN)
    await transport.expect_write(_poll(3), _RETURN)


def _dated_ack(transport):
    return build_frame(
        f"<Result>ACK</Result><Rdt>{transport.clock.stamp()}</Rdt><Reason>Setting</Reason>"
    ).encode()


@pytest.mark.parametrize("dated_first", [False, True])
async def test_mixed_receipts_preserve_independent_evidence(transport, dated_first):
    """A dated receipt and a paired timer receipt may arrive on one connection."""
    first = await transport.first_write()
    if dated_first:
        await transport.receive(_dated_ack(transport), after=3)
    else:
        await transport.receive(_TIMER, after=3)
        await transport.receive(_start(first, 1300001))
    transport.enqueue(_MINIMUM)
    second = await transport.expect_write(_poll(2), _MINIMUM)
    if dated_first:
        await transport.receive(_TIMER, after=3)
        assert transport.outcomes() == [("MODE", "ack")]
        await transport.receive(_event(second, 1300002))
    else:
        await transport.receive(_dated_ack(transport), after=3)
    assert transport.outcomes() == [("MODE", "ack"), ("BAT_MIN", "ack")]
    transport.enqueue(_RETURN)
    await transport.expect_write(_poll(3), _RETURN)


@pytest.mark.parametrize("fault", ["nack", "invalid_timer", "late_event", "bad_subdevice", "prewire"])
async def test_timer_cannot_lift_an_unrelated_fence(transport, fault):
    """Keep ambiguous, late and buffered traffic from reopening the connection."""
    first = await transport.first_write()
    timer = build_frame(_TIMER_ACK.replace("100", "0")).encode() if fault == "invalid_timer" else _TIMER
    await transport.receive(timer, after=3)
    if fault == "nack":
        await transport.receive(build_frame("<Result>NACK</Result><Reason>Setting</Reason>").encode())
    event = _start(first, 1300001)
    if fault == "bad_subdevice":
        body = event.decode().split("<CRC>")[0].removeprefix("<Frame>")
        event = build_frame(body + "<ID_SubD>1</ID_SubD>").encode()
    if fault == "prewire":
        await transport.proxy._handle_twin_frames(event, _SESSION, allow_local_receipt=False)
    else:
        await transport.receive(event, after=58 if fault == "late_event" else 1)
    transport.enqueue(_MINIMUM)
    await transport.receive(_poll(2), after=6)
    assert len(transport.writer.written) == 1


async def test_timer_does_not_make_a_duplicate_poll_eligible(transport):
    """The next slot must be a distinct poll even after exact evidence."""
    first = await transport.first_write()
    await transport.receive(_TIMER, after=3)
    await transport.receive(_event(first, 1300001))
    transport.enqueue(_MINIMUM)
    await transport.receive(_poll(1), after=6)
    assert len(transport.writer.written) == 1
    await transport.expect_write(_poll(2), _MINIMUM)
