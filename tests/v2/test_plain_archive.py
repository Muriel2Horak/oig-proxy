"""Verify archive recovery when only cloud Settings carry a version field."""

from datetime import timedelta

import pytest

from protocol.archive_enrollment import scan_archive_enrollment_with_clock
from protocol.frames import build_frame
from tests.v2.test_archive_enrollment import (
    BASE, BOX, BOX_TASK, CLOUD_TASK, FW_A, FW_B, MODEL, OTHER_BOX, OTHER_MODEL, PEER, PRAGUE,
    ack, firmware_report, poll, replace_wire_fields, setting, wire,
)
from tests.v2.test_archive_enrollment import archive_database  # noqa: F401  # pylint: disable=unused-import


def plain(frame):
    """Reserialize a fixture without its version, retaining a valid frame CRC."""
    return build_frame(frame.split("<ver>", 1)[0].removeprefix("<Frame>"))


def scan(path):
    """Select the CRC-only BOX transport in the production archive scanner."""
    return scan_archive_enrollment_with_clock(
        path, BOX, None, cutoff=(BASE + timedelta(seconds=180)).timestamp(), box_clock_offset=0.0,
    )


def exchange(insert, row, second, *, include_tto=True, msg_id=100):
    """Record a complete accepted exchange on a reusable long connection."""
    insert(row, second, "box_to_cloud", BOX_TASK, plain(poll()), device=BOX)
    insert(row + 1, second + 1, "cloud_to_box", CLOUD_TASK,
           setting(second + 1, include_tto=include_tto, msg_id=msg_id), device=BOX)
    insert(row + 2, second + 4, "box_to_cloud", BOX_TASK, plain(ack(second + 4)))


@pytest.mark.parametrize("include_tto", [True, False])
def test_plain_archive_confirms_distinct_settings_and_tracks_attempts(database, include_tto):
    """Recover the last accepted time and newer counter maxima independently."""
    path, insert = database
    insert(1, 0, "box_to_cloud", BOX_TASK, plain(firmware_report(FW_A)), device=BOX)
    exchange(insert, 2, 1, include_tto=include_tto)
    exchange(insert, 5, 95, include_tto=include_tto, msg_id=101)
    insert(8, 102, "cloud_to_box", CLOUD_TASK, setting(102, include_tto=include_tto, msg_id=130))
    insert(9, 107, "proxy_to_box", 234, setting(107, include_tto=include_tto, msg_id=129))
    result = scan(path)
    assert result is not None
    assert result.profile == MODEL
    assert result.include_tto is include_tto
    assert result.accepted_at == BASE.timestamp() + 99
    assert result.msg_id == 130
    assert result.id_set == int(BASE.timestamp()) + 107
    assert result.firmware == FW_A


@pytest.mark.parametrize("failure", [
    "single", "same_id", "local", "wrong_peer", "wrong_task", "same_task", "bad_crc",
    "echo", "late", "foreign", "bad_poll", "missing_poll", "nack", "versioned", "wrong_ack",
])
def test_plain_archive_rejects_ambiguous_second_confirmation(database, failure):
    """An incomplete, unrelated or repeated exchange cannot supply new proof."""
    path, insert = database
    exchange(insert, 1, 0)
    if failure == "single":
        assert scan(path) is None
        return
    probe = plain(poll())
    if failure == "foreign":
        probe = plain(poll().replace(BOX, OTHER_BOX))
    if failure == "bad_poll":
        probe = build_frame(f"<Result>IsNewSet</Result><ID_Device>{BOX}</ID_Device><Extra>1</Extra>")
    if failure == "versioned":
        probe = poll()
    if failure != "missing_poll":
        insert(4, 10, "box_to_cloud", BOX_TASK, probe, device=BOX)
    direction = "proxy_to_box" if failure == "local" else "cloud_to_box"
    task = BOX_TASK if failure == "same_task" else CLOUD_TASK
    insert(5, 11, direction, task, setting(11, msg_id=100 if failure == "same_id" else 101))
    second = 90 if failure == "late" else 14
    reply = plain(ack(second, echoes="<ID>102</ID>" if failure == "echo" else ""))
    if failure == "bad_crc":
        reply = reply.replace("ACK", "ACK ")
    if failure == "wrong_ack":
        reply = plain(ack(second).replace("Setting", "Table"))
    if failure == "nack":
        reply = plain(ack(second).replace("ACK", "NACK"))
    insert(6, second, "box_to_cloud", 432 if failure == "wrong_task" else BOX_TASK, reply,
           peer="192.0.2.10:30402" if failure == "wrong_peer" else PEER)
    assert scan(path) is None


@pytest.mark.parametrize("failure", [
    "firmware", "layout", "conflict", "broken", "versioned_table", "offline_poll", "counter", "broken_fw",
])
def test_plain_archive_fences_conflicting_evidence(database, failure):
    """Two good receipts cannot override incompatible transport or outbound evidence."""
    path, insert = database
    insert(1, 0, "box_to_cloud", BOX_TASK, plain(firmware_report(FW_A)), device=BOX)
    exchange(insert, 2, 1)
    if failure == "firmware":
        insert(5, 7, "box_to_cloud", BOX_TASK, plain(firmware_report(FW_B, second=7)))
        exchange(insert, 6, 10, msg_id=101)
    else:
        exchange(insert, 5, 10, msg_id=101)
        outbound = setting(17, msg_id=102)
        direction, frame = {
            "layout": ("cloud_to_box", setting(17, msg_id=102, include_tto=False)),
            "conflict": ("cloud_to_box", wire(outbound.split("<ver>")[0][7:], OTHER_MODEL)),
            "broken": ("cloud_to_box", outbound.replace("MODE", "MODX")),
            "versioned_table": ("box_to_cloud", firmware_report(FW_A, second=17)),
            "offline_poll": ("box_to_proxy", poll()),
            "broken_fw": ("box_to_cloud", plain(firmware_report(FW_A)).replace(FW_A, FW_B)),
            "counter": ("cloud_to_box", setting(17, msg_id=0)),
        }[failure]
        insert(8, 17, direction, CLOUD_TASK, frame, device=BOX)
    assert scan(path) is None


def test_archive_rejects_repeated_generic_receipt(database):
    """The clock tolerance must not turn a repeated receipt into independent proof."""
    path, insert = database
    exchange(insert, 1, 0)
    insert(4, 5, "box_to_cloud", BOX_TASK, plain(poll()), device=BOX)
    insert(5, 6, "cloud_to_box", CLOUD_TASK, setting(6, msg_id=101), device=BOX)
    insert(6, 7, "box_to_cloud", BOX_TASK, plain(ack(4)))
    assert scan(path) is None


def _table_stamp(second):
    return (BASE + timedelta(seconds=second)).astimezone(PRAGUE).strftime("%d.%m.%Y %H:%M:%S")


def _event(second, fault):
    stamp = _table_stamp(second if fault != "stale" else second - 300)
    content = "Remotely : tbl_box_prms / MODE: [0]->[1]"
    if fault == "wrong_change":
        content = content.replace("[1]", "[2]")
    device = OTHER_BOX if fault == "foreign" else BOX
    return build_frame(
        f"<TblName>tbl_events</TblName><Reason>Table</Reason><ID_Device>{device}</ID_Device>"
        f"<ID_Set>12345</ID_Set><DT>{stamp}</DT><Type>Setting</Type>"
        f"<Confirm>NoNeed</Confirm><Content>{content}</Content>"
    )


def _timer_prefix(insert, row, second, msg_id, fault):
    command = setting(second + 1, msg_id=msg_id)
    if fault == "duplicate":
        command = replace_wire_fields(command, [(_table_stamp(second + 1), _table_stamp(1))])
    if fault == "stale_tsec":
        prefix = command.split("<TSec>")[0].removeprefix("<Frame>")
        command = wire(prefix + "<TSec>2026-11-05 04:00:00</TSec>")
    insert(row, second, "box_to_cloud", BOX_TASK, plain(poll()), device=BOX)
    insert(row + 1, second + 1, "cloud_to_box", CLOUD_TASK, command, device=BOX)
    extra = build_frame("<Result>ACK</Result><ToDo>GetActual</ToDo>")
    if fault == "early_end":
        insert(row + 2, second + 2, "cloud_to_box", CLOUD_TASK, build_frame("<Result>END</Result>"))
    elif fault == "early_event":
        insert(row + 2, second + 2, "box_to_cloud", BOX_TASK, _event(second + 1, ""))
    else:
        insert(row + 2, second + 2, "proxy_to_box", 450, extra)
    timer = "<Result>ACK</Result><Reason>Setting</Reason><Tmr>100</Tmr>"
    if fault == "missing_ack":
        timer = "<Result>ACK</Result><Reason>Table</Reason>"
    if fault == "bad_ack":
        timer += "<Rdt>invalid</Rdt>"
    insert(row + 3, second + 4, "box_to_cloud", BOX_TASK, build_frame(timer))


def _timer_exchange(insert, row, second, msg_id, *, fault=""):
    """Interleave normal post-ACK table exchanges before the dated evidence."""
    _timer_prefix(insert, row, second, msg_id, fault)
    insert(row + 4, second + 5, "cloud_to_box", CLOUD_TASK, build_frame("<Result>END</Result>"))
    actual = build_frame(
        f"<TblName>tbl_actual</TblName><Reason>Table</Reason><ID_Device>{BOX}</ID_Device>"
        f"<ID_Set>12345</ID_Set><DT>{_table_stamp(second + 6)}</DT>"
    )
    direction, task, frame = {
        "poll": ("box_to_cloud", BOX_TASK, plain(poll())),
        "new_command": ("cloud_to_box", CLOUD_TASK, setting(second + 8, msg_id=111)),
        "local_command": ("proxy_to_box", 451, setting(second + 8, msg_id=112)),
        "task_change": ("box_to_cloud", BOX_TASK + 1, actual),
    }.get(fault, ("box_to_cloud", BOX_TASK, actual))
    insert(row + 5, second + 8, direction, task, frame, device=BOX)
    insert(row + 6, second + 9, "cloud_to_box", CLOUD_TASK, build_frame("<Result>ACK</Result>"))
    insert(row + 7, second + 10, "proxy_to_box", 452, build_frame("<Result>ACK</Result>"))
    if fault in {"missing_event", "early_event"}:
        return
    event = _event(5 if fault == "duplicate" else second + 5, fault)
    insert(row + 8, second + (65 if fault == "late" else 19), "box_to_cloud",
           BOX_TASK + 1 if fault == "wrong_task" else BOX_TASK, event,
           peer="192.0.2.10:30402" if fault == "wrong_peer" else PEER)


def test_archive_pairs_identical_timer_acks_with_independent_events(database):
    """Two distinct dated outcomes prove two otherwise indistinguishable timer ACKs."""
    path, insert = database
    _timer_exchange(insert, 1, 0, 100)
    assert scan(path) is None
    _timer_exchange(insert, 10, 90, 101)
    insert(19, 110, "cloud_to_box", CLOUD_TASK, setting(110, msg_id=102))
    result = scan(path)
    assert result is not None
    assert result.profile == MODEL
    assert result.accepted_at == BASE.timestamp() + 94
    assert result.msg_id == 102
    assert result.id_set == int(BASE.timestamp()) + 110


@pytest.mark.parametrize("fault", [
    "early_end", "early_event", "missing_ack", "bad_ack", "missing_event", "wrong_peer",
    "wrong_task", "task_change", "foreign", "wrong_change", "stale", "stale_tsec", "late",
    "poll", "new_command", "local_command",
])
def test_archive_timer_ack_needs_a_matching_event_on_original_flow(database, fault):
    """A second timer ACK without a correlated change must not enable writes."""
    path, insert = database
    _timer_exchange(insert, 1, 0, 100)
    _timer_exchange(insert, 10, 90, 101, fault=fault)
    assert scan(path) is None


def test_archive_rejects_repeated_event_even_when_both_command_dates_match(database):
    """A repeated BOX event cannot identify another otherwise eligible timer ACK."""
    path, insert = database
    _timer_exchange(insert, 1, 0, 100)
    _timer_exchange(insert, 10, 20, 101, fault="duplicate")
    assert scan(path) is None


def test_versioned_box_does_not_substitute_an_event_for_rdt(database):
    """The CRC-only exception cannot substitute for a versioned BOX receipt."""
    path, insert = database
    insert(1, 0, "box_to_cloud", BOX_TASK, poll(), device=BOX)
    insert(2, 1, "cloud_to_box", CLOUD_TASK, setting(1, msg_id=100), device=BOX)
    timer = build_frame("<Result>ACK</Result><Reason>Setting</Reason><Tmr>100</Tmr>")
    insert(3, 4, "box_to_cloud", BOX_TASK, timer)
    insert(4, 5, "cloud_to_box", CLOUD_TASK, build_frame("<Result>END</Result>"))
    insert(5, 19, "box_to_cloud", BOX_TASK, _event(5, ""))
    assert scan_archive_enrollment_with_clock(
        path, BOX, MODEL, cutoff=(BASE + timedelta(seconds=40)).timestamp(), box_clock_offset=0.0,
    ) is None


_OTHER_PEER = "192.0.2.10:30402"


def _interrupted_exchange(insert, interruption, *, before_ack=True, dated=False):
    """Place an intervening capture on either side of the second BOX ACK."""
    _timer_exchange(insert, 1, 0, 100)
    insert(10, 80, "box_to_cloud", BOX_TASK, plain(poll()), device=BOX)
    insert(11, 81, "cloud_to_box", CLOUD_TASK, setting(81, msg_id=101), device=BOX)
    reply = build_frame("<Result>ACK</Result><Reason>Setting</Reason><Tmr>100</Tmr>")
    direction, task, frame, peer, device = interruption
    insert(12 if before_ack else 14, 82 if before_ack else 86, direction, task, frame,
           peer=peer, device=device)
    first = 13 if before_ack else 12
    insert(first, 84, "box_to_cloud", BOX_TASK, plain(ack(84)) if dated else reply)
    insert(first + 1, 85, "cloud_to_box", CLOUD_TASK, build_frame("<Result>END</Result>"))
    insert(15, 92, "box_to_cloud", BOX_TASK, _event(82, ""))


@pytest.mark.parametrize("direction", ["cloud_to_box", "proxy_to_box"])
@pytest.mark.parametrize("before_ack", [True, False])
def test_archive_rejects_competing_command_on_another_connection(database, direction, before_ack):
    """A competing same-device write can explain the event on the original connection."""
    path, insert = database
    command = setting(82 if before_ack else 86, msg_id=102)
    _interrupted_exchange(insert, (direction, 901, command, _OTHER_PEER, BOX), before_ack=before_ack)
    assert scan(path) is None


@pytest.mark.parametrize("peer", [PEER, _OTHER_PEER])
def test_archive_rejects_pre_ack_event_repeated_after_timer(database, peer):
    """A repeated table cannot supply fresh evidence after the ACK."""
    path, insert = database
    task = BOX_TASK if peer == PEER else 904
    _interrupted_exchange(insert, ("box_to_cloud", task, _event(82, ""), peer, BOX))
    assert scan(path) is None


def test_archive_rejects_cloud_table_ack_between_command_and_timer(database):
    """An intervening cloud response has already ended the pending exchange."""
    path, insert = database
    reply = build_frame("<Result>ACK</Result><Reason>Table</Reason>")
    _interrupted_exchange(insert, ("cloud_to_box", CLOUD_TASK, reply, PEER, BOX))
    assert scan(path) is None


@pytest.mark.parametrize("before_ack", [True, False])
def test_archive_keeps_unrelated_device_traffic_separate(database, before_ack):
    """A write to a different device cannot explain this BOX event."""
    path, insert = database
    other = replace_wire_fields(setting(82 if before_ack else 86, msg_id=102), [(BOX, OTHER_BOX)])
    message = ("cloud_to_box", 901, other, _OTHER_PEER, OTHER_BOX)
    _interrupted_exchange(insert, message, before_ack=before_ack)
    result = scan(path)
    assert result is not None
    assert result.msg_id == 101


def test_archive_preserves_dated_receipt_despite_other_peer_command(database):
    """Do not change the Rdt path when tightening timer-only evidence."""
    path, insert = database
    command = setting(82, msg_id=102)
    _interrupted_exchange(insert, ("cloud_to_box", 901, command, _OTHER_PEER, BOX), dated=True)
    result = scan(path)
    assert result is not None
    assert result.msg_id == 102
