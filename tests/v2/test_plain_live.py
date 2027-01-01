"""Verify live enrollment on a CRC-only BOX connection without a capture archive."""

import pytest

from protocol.frames import build_frame
from protocol.ver_profile import VerProfiles
from tests.v2.test_archive_enrollment import BASE, BOX, MODEL, OTHER_BOX, replace_wire_fields, setting
from tests.v2.test_wire_profile_qualification import Clock, FW_A, box_proof, cloud_transaction


SESSION = "plain-live"


def _live_box(*, distinct=6):
    clock = Clock()
    clock.now = BASE.timestamp()
    profiles = VerProfiles(clock=clock)
    for index in range(6):
        clock.step(5)
        frame = build_frame(
            f"<TblName>tbl_actual</TblName><ID_Set>{1234000 + index % distinct}</ID_Set>"
            f"<DT>{clock.stamp()}</DT><Reason>Table</Reason><ID_Device>{BOX}</ID_Device>"
            f"<Sample>{index}</Sample>"
        ).encode()
        profiles.observe_box(frame, SESSION)
    return profiles, clock


def _reply(clock, fault):
    result = "NACK" if fault == "nack" else "ACK"
    stamp = clock.stamp(offset={"stale": -3600, "repeat_ack": -5}.get(fault, 0))
    rdt = "" if fault == "missing_rdt" else f"<Rdt>{stamp}</Rdt>"
    echoes = {
        "wrong_echo": "<ID>999</ID>",
        "wrong_device": f"<ID_Device>{OTHER_BOX}</ID_Device>",
    }
    return build_frame(
        f"<Result>{result}</Result>{rdt}<Reason>Setting</Reason>{echoes.get(fault, '')}"
    ).encode()


def _exchange(profiles, clock, msg_id, *, include_tto=True, fault=None):
    clock.step()
    if fault != "reuse_poll":
        device = OTHER_BOX if fault == "foreign_poll" else BOX
        lat = "" if fault == "missing_lat" else "<Lat>2314</Lat>"
        poll = build_frame(f"<Result>IsNewSet</Result><ID_Device>{device}</ID_Device>{lat}")
        profiles.observe_box(poll.encode(), SESSION)
    if fault == "local":
        profiles.note_local_send(SESSION)
    clock.step()
    second = int(clock.now - BASE.timestamp())
    command = setting(second - 3600 if fault == "stale_setting" else second, include_tto=include_tto, msg_id=msg_id)
    if fault == "foreign_setting":
        command = replace_wire_fields(command, [(BOX, OTHER_BOX)])
    profiles.observe_cloud(command.encode(), "other" if fault == "cloud_session" else SESSION)
    clock.step(3)
    profiles.observe_box(_reply(clock, fault), "other" if fault == "ack_session" else SESSION)


@pytest.mark.parametrize("include_tto", [True, False])
def test_plain_live_requires_two_independent_acknowledged_settings(include_tto):
    """Two consistent, accepted cloud commands establish the exact live layout."""
    profiles, clock = _live_box()
    _exchange(profiles, clock, 100, include_tto=include_tto)
    assert profiles.status(BOX).profile is None
    _exchange(profiles, clock, 101, include_tto=include_tto)
    status = profiles.status(BOX)
    assert status.reason == "ready"
    assert status.profile == MODEL
    assert status.plain
    assert status.include_tto is include_tto
    assert profiles.status(OTHER_BOX).profile is None


@pytest.mark.parametrize("fault", [
    "reuse_poll", "missing_lat", "foreign_poll", "cloud_session", "ack_session",
    "wrong_echo", "wrong_device", "stale", "missing_rdt", "nack", "local",
    "duplicate_id", "conflicting_layout", "repeated_table_id", "foreign_setting", "stale_setting", "repeat_ack",
])
def test_plain_live_rejects_unproven_second_confirmation(fault):
    """Neither an unrelated receipt nor a repeated observation can establish readiness."""
    profiles, clock = _live_box(distinct=5 if fault == "repeated_table_id" else 6)
    _exchange(profiles, clock, 100)
    _exchange(profiles, clock, 100 if fault == "duplicate_id" else 101,
              include_tto=fault != "conflicting_layout", fault=fault)
    assert profiles.status(BOX).profile is None
    assert profiles.status(OTHER_BOX).profile is None


_TIMER_ACK = "<Result>ACK</Result><Reason>Setting</Reason><Tmr>100</Tmr>"
_CHANGE = "Remotely : tbl_box_prms / MODE: [0]->[1]"


def _remote_change(msg_id, stamp, fault):
    content = {
        "wrong_value": _CHANGE.replace("[1]", "[3]"),
        "unchanged": _CHANGE.replace("[0]", "[1]"),
        "extra_text": _CHANGE + " (pending)",
        "wrong_table": _CHANGE.replace("tbl_box_prms", "tbl_invertor_prms"),
        "wrong_key": _CHANGE.replace("MODE", "SA"),
        "not_remote": _CHANGE.replace("Remotely", "Locally"),
    }.get(fault, _CHANGE)
    device = OTHER_BOX if fault == "foreign_event" else BOX
    return build_frame(
        f"<TblName>tbl_events</TblName><Reason>Table</Reason><ID_Device>{device}</ID_Device>"
        f"<ID_Set>{90000 + msg_id}</ID_Set><DT>{stamp}</DT><Type>Setting</Type>"
        f"<Confirm>NoNeed</Confirm><Content>{content}</Content>"
    ).encode()


def _timer_receipt(profiles, fault):
    if fault == "no_ack":
        return
    receipt = {
        "missing_tmr": "<Result>ACK</Result><Reason>Setting</Reason>",
        "bad_rdt": _TIMER_ACK.replace("<Reason>", "<Rdt>invalid</Rdt><Reason>"),
        "nack": _TIMER_ACK.replace("ACK", "NACK"),
    }.get(fault, _TIMER_ACK)
    profiles.observe_box(build_frame(receipt).encode(), "other" if fault == "ack_session" else SESSION)


def _interrupt_event_wait(profiles, fault, second, poll):
    if fault == "local_send":
        profiles.note_local_send(SESSION)
    elif fault == "intervening_setting":
        profiles.observe_cloud(setting(second + 8, msg_id=102).encode(), SESSION)
    elif fault == "local_nack":
        profiles.observe_box(build_frame("<Result>NACK</Result>").encode(), SESSION)
    elif fault == "cloud_nack":
        profiles.observe_cloud(build_frame("<Result>NACK</Result>").encode(), SESSION)
    elif fault == "new_poll":
        profiles.observe_box(build_frame(poll).encode(), SESSION)


def _timer_exchange(profiles, clock, msg_id, *, delay=0, fault=None):
    """Deliver the exchange and unrelated traffic, leaving the final event to the caller."""
    clock.step()
    poll = f"<Result>IsNewSet</Result><ID_Device>{BOX}</ID_Device><Lat>2314</Lat>"
    profiles.observe_box(build_frame(poll).encode(), SESSION)
    clock.step()
    second = int(clock.now - BASE.timestamp())
    # The event belongs to the command's local DT, which can precede the UTC send time.
    # Replay the first command's DT in the duplicate case so the prior event still matches its text and DT.
    offset = -25 if fault == "duplicate_event" else -5
    command = replace_wire_fields(setting(second + offset, msg_id=msg_id), [
        (clock.stamp(utc=True, offset=offset), clock.stamp(utc=True)),
    ])
    stamp = clock.stamp(offset=offset + delay)
    profiles.observe_cloud(command.encode(), SESSION)
    clock.step(2)
    _timer_receipt(profiles, fault)
    assert profiles.status(BOX).profile is None
    profiles.observe_cloud(build_frame("<Result>END</Result>").encode(), SESSION)
    clock.step(6)
    actual = build_frame(
        f"<TblName>tbl_actual</TblName><Reason>Table</Reason><ID_Device>{BOX}</ID_Device>"
        f"<ID_Set>{80000 + msg_id}</ID_Set><DT>{clock.stamp()}</DT><Sample>{msg_id}</Sample>"
    )
    profiles.observe_box(actual.encode(), SESSION)
    profiles.observe_cloud(build_frame("<Result>ACK</Result>").encode(), SESSION)
    _interrupt_event_wait(profiles, fault, second, poll)
    clock.step(90 if fault == "late" else 10)
    assert profiles.status(BOX).profile is None
    return _remote_change(msg_id, stamp, fault)


def test_plain_live_timer_ack_needs_a_matching_event_for_each_command():
    """Two identical timer ACKs count only with distinct same-session Setting events."""
    profiles, clock = _live_box()
    first = _timer_exchange(profiles, clock, 100)
    profiles.observe_box(first, SESSION)
    assert profiles.status(BOX).profile is None
    second = _timer_exchange(profiles, clock, 101, delay=4)
    profiles.observe_box(second, SESSION)
    status = profiles.status(BOX)
    assert status.reason == "ready"
    assert status.profile == MODEL
    assert status.plain
    assert status.include_tto


@pytest.mark.parametrize("fault", [
    "ack_session", "event_session", "foreign_event", "local_send", "duplicate_event", "no_ack",
    "wrong_value", "unchanged", "wrong_key", "wrong_table", "extra_text", "not_remote", "wrong_time",
    "missing_tmr", "bad_rdt", "nack", "late", "intervening_setting", "local_nack", "cloud_nack", "new_poll",
])
def test_plain_live_timer_ack_rejects_unrelated_or_ambiguous_evidence(fault):
    """No second confirmation from an orphaned, mistimed or mismatched event."""
    profiles, clock = _live_box()
    first = _timer_exchange(profiles, clock, 100)
    profiles.observe_box(first, SESSION)
    second = _timer_exchange(profiles, clock, 101, delay=-30 if fault == "wrong_time" else 4, fault=fault)
    event = first if fault == "duplicate_event" else second
    profiles.observe_box(event, "other" if fault == "event_session" else SESSION)
    assert profiles.status(BOX).profile is None
    assert profiles.status(OTHER_BOX).profile is None


def _parallel_write(profiles, clock, device, local):
    other_poll = f"<Result>IsNewSet</Result><ID_Device>{device}</ID_Device><Lat>2314</Lat>"
    profiles.observe_box(build_frame(other_poll).encode(), "parallel")
    if local:
        profiles.note_local_send("parallel")
    else:
        second = int(clock.now - BASE.timestamp())
        command = replace_wire_fields(setting(second, msg_id=102), [(BOX, device)])
        profiles.observe_cloud(command.encode(), "parallel")


@pytest.mark.parametrize("device", [BOX, OTHER_BOX])
@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize("before_ack", [False, True])
def test_timer_evidence_cannot_cross_a_second_command_for_the_same_device(device, local, before_ack):
    """A competing command invalidates timer evidence only for its own BOX."""
    profiles, clock = _live_box()
    profiles.observe_box(_timer_exchange(profiles, clock, 100), SESSION)
    poll = f"<Result>IsNewSet</Result><ID_Device>{BOX}</ID_Device><Lat>2314</Lat>"
    profiles.observe_box(build_frame(poll).encode(), SESSION)
    clock.step()
    profiles.observe_cloud(setting(int(clock.now - BASE.timestamp()), msg_id=101).encode(), SESSION)
    clock.step()
    if before_ack:
        _parallel_write(profiles, clock, device, local)
    _timer_receipt(profiles, None)
    if not before_ack:
        _parallel_write(profiles, clock, device, local)
    clock.step()
    profiles.observe_box(_remote_change(101, clock.stamp(), None), SESSION)
    assert (profiles.status(BOX).profile is not None) == (device != BOX)


@pytest.mark.parametrize("interruption", ["stale_event", "box_ack"])
def test_timer_evidence_stops_on_ambiguous_intervening_box_traffic(interruption):
    """A later arrival cannot silently replace the first unqualified event or receipt."""
    profiles, clock = _live_box()
    profiles.observe_box(_timer_exchange(profiles, clock, 100), SESSION)
    second = _timer_exchange(profiles, clock, 101, delay=4)
    if interruption == "stale_event":
        profiles.observe_box(_remote_change(102, clock.stamp(offset=-3600), None), SESSION)
    else:
        profiles.observe_box(build_frame("<Result>ACK</Result><Reason>Table</Reason>").encode(), SESSION)
    profiles.observe_box(second, SESSION)
    assert profiles.status(BOX).profile is None


@pytest.mark.parametrize("dated_first", [False, True])
def test_plain_live_mixed_receipts_each_require_their_own_evidence(dated_first):
    """A dated receipt retains its meaning beside an independently confirmed timer ACK."""
    profiles, clock = _live_box()
    for msg_id, dated in ((100, dated_first), (101, not dated_first)):
        if dated:
            _exchange(profiles, clock, msg_id)
        else:
            event = _timer_exchange(profiles, clock, msg_id, delay=4)
            profiles.observe_box(event, SESSION)
        assert profiles.status(BOX).profile == (None if msg_id == 100 else MODEL)


@pytest.mark.parametrize("tto", [False, True])
def test_versioned_box_still_requires_dated_confirmation(tto):
    """Timer events never change the receipt rules for versioned BOX tables."""
    clock = Clock()
    profiles = VerProfiles(clock=clock)
    model = (MODEL.zero_count, MODEL.xor_key)
    box_proof(profiles, clock, BOX, model, FW_A)
    for msg_id in (100, 101):
        cloud_transaction(profiles, clock, BOX, model, session=SESSION, include_tto=tto, ack=False, close=False)
        _timer_receipt(profiles, None)
        profiles.observe_box(_remote_change(msg_id, clock.stamp(), None), SESSION)
        profiles.close_session(SESSION)
    assert profiles.status(BOX).profile is None
    cloud_transaction(profiles, clock, BOX, model, include_tto=tto)
    assert profiles.status(BOX).profile == MODEL
    assert profiles.status(BOX).include_tto is tto
