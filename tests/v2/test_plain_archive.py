"""Verify archive recovery when only cloud Settings carry a version field."""

from datetime import timedelta

import pytest

from protocol.archive_enrollment import scan_archive_enrollment_with_clock
from protocol.frames import build_frame
from tests.v2.test_archive_enrollment import (
    BASE, BOX, BOX_TASK, CLOUD_TASK, FW_A, FW_B, MODEL, OTHER_BOX, OTHER_MODEL, PEER,
    ack, firmware_report, poll, setting, wire,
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
