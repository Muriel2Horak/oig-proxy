"""Exercise a native MODE event and its follow-up readback on one BOX session."""

# pylint: disable=protected-access
from datetime import datetime, timedelta
import logging
from types import SimpleNamespace
import time
from unittest.mock import Mock

import pytest

from protocol.ver_profile import native_frame_fields
from proxy import server as server_module
from twin import delivery as delivery_module
from tests.v2.test_integration import MODEL, POLL, TEST_BOX, _send_poll
from tests.v2.test_main_integration import _prepare_mode_receipt
from tests.v2.test_wire_profile_qualification import native


def _poll(marker):
    return native(
        f"<Result>IsNewSet</Result><ID_Device>{TEST_BOX}</ID_Device><Lat>{marker}</Lat>", MODEL,
    )


def _setting_ack(date, *, sa_id=None, result="ACK"):
    echo = ""
    if sa_id is not None:
        echo = f"<ID>{sa_id}</ID><TblName>tbl_box_prms</TblName><TblItem>SA</TblItem>"
    return native(
        f"<Result>{result}</Result><Rdt>{date.isoformat()}</Rdt><Reason>Setting</Reason>{echo}", MODEL,
    )


async def _expect_forwarded(app, writer, frame):
    forwarded = await _send_poll(app.proxy, writer, poll=frame)
    forwarded.write.assert_called_once_with(frame)


async def _mode_flow(make_config, monkeypatch, writer, *, source):
    clock = Mock(return_value=0.0)
    wall_start = time.time()

    def wall_time():
        return wall_start + clock()

    class ReplayDatetime(datetime):
        """Keep the Setting allocator aligned with the replay clock."""

        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(wall_time(), tz)

    clocks = SimpleNamespace(monotonic=clock, time=wall_time)
    monkeypatch.setattr(delivery_module, "time", clocks)
    monkeypatch.setattr(delivery_module, "datetime", ReplayDatetime)
    monkeypatch.setattr(server_module, "time", clocks)
    app, results = await _prepare_mode_receipt(
        make_config(control_mqtt_enabled=True), clock, source, writer,
    )

    def advance(seconds):
        clock.return_value = seconds
        app.twin_delivery._profiles._clock.now = wall_time()

    advance(0.0)
    return app, advance, results


async def _confirm_mode_by_event(make_config, monkeypatch, writer):
    app, advance, results = await _mode_flow(make_config, monkeypatch, writer, source="local")
    audit = []
    app.twin_delivery._telemetry_collector = SimpleNamespace(record_setting_audit_step=audit.append)
    assert app.twin_delivery.inflight() == ("tbl_box_prms", "MODE")
    fields = native_frame_fields(writer.written[0])
    assert fields is not None
    event_date = datetime.strptime(fields["DT"], "%d.%m.%Y %H:%M:%S") + timedelta(seconds=1)
    event = native(
        f"<TblName>tbl_events</TblName><ID_Device>{TEST_BOX}</ID_Device>"
        f"<ID_Set>1234100</ID_Set><DT>{event_date.isoformat()}</DT><Reason>Table</Reason>"
        "<Type>Setting</Type><Content>Remotely : tbl_box_prms / MODE: [3]-&gt;[1]</Content>",
        MODEL,
    )
    await _expect_forwarded(app, writer, event)
    assert [(result["key"], result["result"], result["evidence"]) for result in results] == [
        ("MODE", "ack", "setting_event"),
    ]
    assert [(record.key, record.step) for record in audit] == [("MODE", "ack_tbl_events")]
    assert app.twin_delivery.inflight() is None
    assert len(writer.written) == 1
    return app, advance, results


@pytest.mark.asyncio
@pytest.mark.parametrize("echo_receipt", [
    pytest.param(False, id="distinct-poll-timeout"),
    pytest.param(True, id="identical-poll-echoed-ack"),
])
async def test_event_confirmed_mode_gets_one_due_readback_on_same_session(
    make_config, monkeypatch, dummy_writer_factory, caplog, echo_receipt,
):
    """Send SA at the deadline and keep an anonymous prior reply uncorrelated."""
    writer = dummy_writer_factory()
    app, advance, results = await _confirm_mode_by_event(make_config, monkeypatch, writer)

    advance(59.0)
    await _expect_forwarded(app, writer, _poll(59))
    assert len(writer.written) == 1

    advance(60.0)
    due_poll = POLL if echo_receipt else _poll(60)
    forwarded = await _send_poll(app.proxy, writer, poll=due_poll)
    assert len(writer.written) == 2, "Expected SA on the first qualified IsNew at the deadline"
    forwarded.write.assert_not_called()
    sa = native_frame_fields(writer.written[-1])
    assert sa is not None
    assert (sa["TblName"], sa["TblItem"], sa["NewValue"]) == ("tbl_box_prms", "SA", "1")
    assert app.twin_delivery.inflight() == ("tbl_box_prms", "SA")
    box_epoch = app.twin_delivery._profiles.box_clock_epoch(TEST_BOX)
    assert app.proxy._readback.response_deadline_for(
        "tbl_box_prms", "MODE", 1, box_epoch=box_epoch,
    ) == 180.0

    advance(61.0)
    late_date = datetime.strptime(sa["DT"], "%d.%m.%Y %H:%M:%S") + timedelta(seconds=1)
    await _send_poll(app.proxy, writer, poll=_setting_ack(late_date))
    assert [result["key"] for result in results] == ["MODE"]
    assert app.twin_delivery.inflight() == ("tbl_box_prms", "SA")

    table = native(
        f"<TblName>tbl_box_prms</TblName><ID_Device>{TEST_BOX}</ID_Device>"
        f"<ID_Set>1234101</ID_Set><DT>{late_date.isoformat()}</DT>"
        "<Reason>Table</Reason><MODE>1</MODE>",
        MODEL,
    )
    with caplog.at_level(logging.INFO, logger="parameter_refresh"):
        await _expect_forwarded(app, writer, table)
    assert app.proxy._readback.response_deadline_for(
        "tbl_box_prms", "MODE", 1, box_epoch=box_epoch,
    ) is None
    assert "Parameter readback confirmed for tbl_box_prms:MODE" in caplog.messages

    advance(62.0)
    if echo_receipt:
        await _send_poll(app.proxy, writer, poll=_setting_ack(late_date, sa_id=sa["ID"]))
        assert [(result["key"], result["result"]) for result in results] == [
            ("MODE", "ack"), ("SA", "ack"),
        ]
        assert app.twin_delivery.inflight() is None

    await _expect_forwarded(app, writer, due_poll if echo_receipt else _poll(62))
    assert len(writer.written) == 2

    advance(121.0)
    await _expect_forwarded(app, writer, _poll(121))
    assert app.twin_delivery.inflight() is None
    assert len(writer.written) == 2


@pytest.mark.asyncio
async def test_event_confirmed_socket_still_blocks_generic_queued_mutation(
    make_config, monkeypatch, dummy_writer_factory, caplog,
):
    """Keep the same-session exception exclusive to the automatic SA readback."""
    writer = dummy_writer_factory()
    app, advance, _ = await _confirm_mode_by_event(make_config, monkeypatch, writer)
    setting = app.twin_handler.admit_message(f"oig_local/{TEST_BOX}/set/tbl_box_prms/MODE", b"0")
    assert setting is not None

    advance(60.0)
    with caplog.at_level(logging.INFO, logger="twin.delivery"):
        await _expect_forwarded(app, writer, _poll(61))
    assert len(writer.written) == 1
    assert app.twin_queue.get("tbl_box_prms", "MODE", device_id=TEST_BOX) is setting
    assert any("reason=reply_quarantine" in message for message in caplog.messages)

    other_socket = dummy_writer_factory()
    await _send_poll(app.proxy, other_socket, session_id="fresh-flow", poll=_poll(62))
    sent, = other_socket.written
    fields = native_frame_fields(sent)
    assert fields is not None
    assert (fields["TblItem"], fields["NewValue"]) == ("MODE", "0")


def _wire_date(frame):
    return datetime.strptime(native_frame_fields(frame)["DT"], "%d.%m.%Y %H:%M:%S")


def _sa_event(date, counter=1234100):
    return native(
        f"<TblName>tbl_events</TblName><ID_Device>{TEST_BOX}</ID_Device>"
        f"<ID_Set>{counter}</ID_Set><DT>{date.isoformat()}</DT><Reason>Table</Reason>"
        "<Type>Setting</Type><Content>Remotely : tbl_box_prms / SA: [0]-&gt;[1]</Content>",
        MODEL,
    )


@pytest.fixture
def cloud_mode_readback(make_config, monkeypatch, dummy_writer_factory):
    """Set up a confirmed cloud MODE and the first reactive SA on the same socket."""
    async def start(first_receipt):
        writer = dummy_writer_factory()
        app, advance, results = await _mode_flow(make_config, monkeypatch, writer, source="cloud")
        cloud_date = datetime.fromisoformat(native_frame_fields(writer.written[0])["DT"])
        await _expect_forwarded(app, writer, _setting_ack(cloud_date + timedelta(seconds=1)))
        assert [(result["key"], result["result"]) for result in results] == [("MODE", "ack")]

        advance(60.0)
        forwarded = await _send_poll(app.proxy, writer, poll=_poll(60))
        forwarded.write.assert_not_called()
        assert native_frame_fields(writer.written[-1])["TblItem"] == "SA"
        if first_receipt:
            first_date = _wire_date(writer.written[-1]) + timedelta(seconds=1)
            receipt = _sa_event(first_date) if first_receipt == "setting_event" else _setting_ack(first_date)
            advance(61.0)
            await _send_poll(app.proxy, writer, poll=receipt)
            assert [(result["key"], result["evidence"]) for result in results] == [
                ("MODE", "protocol_ack"), ("SA", first_receipt),
            ]
        return app, advance, writer

    return start


async def _qualify_retry_receipt(app, writer, first_receipt):
    first_sa, retry_sa = writer.written[1:]
    first_id = native_frame_fields(first_sa)["ID"]
    retry = native_frame_fields(retry_sa)
    assert (retry["TblItem"], retry["NewValue"]) == ("SA", "1")
    assert retry["ID"] != first_id

    receipt_date = _wire_date(retry_sa) + timedelta(seconds=1)
    await _send_poll(app.proxy, writer, poll=_setting_ack(receipt_date))
    await _send_poll(app.proxy, writer, poll=_setting_ack(receipt_date, result="NACK"))
    await _send_poll(app.proxy, writer, poll=_setting_ack(receipt_date, sa_id=first_id))
    await _expect_forwarded(app, writer, _sa_event(_wire_date(first_sa) + timedelta(seconds=1)))
    if first_receipt != "setting_event":
        await _expect_forwarded(app, writer, _sa_event(receipt_date, counter=1234099))
    assert app.twin_delivery.inflight() == ("tbl_box_prms", "SA")
    if first_receipt == "setting_event":
        await _expect_forwarded(app, writer, _sa_event(receipt_date, counter=1234101))
    else:
        await _send_poll(app.proxy, writer, poll=_setting_ack(receipt_date, sa_id=retry["ID"]))
    assert app.twin_delivery.inflight() is None
    return receipt_date


@pytest.mark.asyncio
@pytest.mark.parametrize("table_arrives", [True, False], ids=["readback-confirmed", "final-timeout"])
@pytest.mark.parametrize("first_receipt", ["setting_event", "protocol_ack", None])
async def test_missing_mode_readback_retries_sa_once_on_same_session(
    cloud_mode_readback, caplog, table_arrives, first_receipt,
):
    """Keep the original MODE and allow a single bounded SA retry after the response window."""
    app, advance, writer = await cloud_mode_readback(first_receipt)

    advance(179.0)
    await _expect_forwarded(app, writer, _poll(179))
    assert len(writer.written) == 2
    if first_receipt == "setting_event":
        queued_sa = app.twin_handler.admit_message(f"oig_local/{TEST_BOX}/set/tbl_box_prms/SA", b"1")
        assert queued_sa is not None

    advance(180.0)
    forwarded = await _send_poll(app.proxy, writer, poll=_poll(60))
    assert len(writer.written) == 3, "The next valid poll must send the one SA retry on this socket"
    forwarded.write.assert_not_called()
    advance(181.0)
    receipt_date = await _qualify_retry_receipt(app, writer, first_receipt)

    if table_arrives:
        table = native(
            f"<TblName>tbl_box_prms</TblName><ID_Device>{TEST_BOX}</ID_Device>"
            f"<ID_Set>1234102</ID_Set><DT>{receipt_date.isoformat()}</DT>"
            "<Reason>Table</Reason><MODE>1</MODE>", MODEL,
        )
        with caplog.at_level(logging.INFO, logger="parameter_refresh"):
            await _expect_forwarded(app, writer, table)
        assert "Parameter readback confirmed for tbl_box_prms:MODE" in caplog.messages

    advance(301.0)
    await _expect_forwarded(app, writer, _poll(301))
    assert [native_frame_fields(frame)["TblItem"] for frame in writer.written] == ["MODE", "SA", "SA"]
    assert caplog.messages.count("Parameter readback timeout for tbl_box_prms:MODE") == (0 if table_arrives else 1)
