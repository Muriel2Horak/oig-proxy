"""Verify live enrollment on a CRC-only BOX connection without a capture archive."""

import pytest

from protocol.frames import build_frame
from protocol.ver_profile import VerProfiles
from tests.v2.test_archive_enrollment import BASE, BOX, MODEL, OTHER_BOX, replace_wire_fields, setting
from tests.v2.test_wire_profile_qualification import Clock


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
