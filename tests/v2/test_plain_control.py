"""Exercise a CRC-only BOX transport through the production archive and write gates."""

# pylint: disable=protected-access
from datetime import timedelta
import json

import pytest

from protocol.frames import build_frame
from protocol.ver_profile import native_frame_fields
from twin.delivery import TwinDelivery
from twin.state import TwinQueue
from tests.v2.test_archive_enrollment import (
    BASE, BOX, BOX_TASK, CLOUD_TASK, MODEL, OTHER_BOX, PRAGUE, poll, setting,
)
from tests.v2.test_archive_enrollment import archive_database  # noqa: F401  # pylint: disable=unused-import
from tests.v2.test_wire_profile_qualification import (
    FW_A, FW_B, Clock, cloud_setting, learner, observation,
)


MODEL_ARGS = (MODEL.zero_count, MODEL.xor_key)
SESSION = "plain-session"
pytestmark = pytest.mark.asyncio


def _poll(device=BOX):
    return build_frame(f"<Result>IsNewSet</Result><ID_Device>{device}</ID_Device><Lat>234</Lat>")


def _exchange(insert, start, msg_id, *, confirmed=True):
    row = 1 + start // 10 * 3
    insert(row, start, "box_to_cloud", BOX_TASK + start, _poll(), device=BOX)
    insert(row + 1, start + 1, "cloud_to_box", CLOUD_TASK + start,
           setting(start + 1, msg_id=msg_id), device=BOX)
    if confirmed:
        local = (BASE + timedelta(seconds=start + 4)).astimezone(PRAGUE)
        ack = build_frame(
            f"<Result>ACK</Result><Rdt>{local:%Y-%m-%d %H:%M:%S}</Rdt><Reason>Setting</Reason>"
        )
        insert(row + 2, start + 4, "box_to_cloud", BOX_TASK + start, ack)


def _clock():
    clock = Clock()
    clock.now = BASE.timestamp() + 30
    return clock


def _delivery(path, clock, *, enabled=True):
    queue = TwinQueue()
    delivery = TwinDelivery(
        queue, None, archive_path=path, box_writes_enabled=enabled,
        counter_state_path=path.with_name("counters.json"),
    )
    delivery._archive_cutoff = clock.now
    delivery._profiles = learner(clock, state_path=path.with_name("profile.json"))
    return delivery, queue


def _table(clock, *, firmware=None, offset=0):
    clock.step()
    table = "tbl_box_prms" if firmware else "tbl_actual"
    suffix = f"<SW>{firmware}</SW>" if firmware else ""
    return build_frame(
        f"<TblName>{table}</TblName><ID_Set>{1200000 + clock.count}</ID_Set>"
        f"<DT>{clock.stamp(offset=offset)}</DT><Reason>Table</Reason>"
        f"<ID_Device>{BOX}</ID_Device>{suffix}"
    ).encode()


def _fresh(delivery, clock):
    for _ in range(6):
        delivery.observe_box_profile(_table(clock), SESSION, BOX)
    delivery.observe_box_profile(_poll().encode(), SESSION, BOX)


def _live_exchange(delivery, clock):
    clock.step()
    delivery.observe_box_profile(_poll().encode(), SESSION, BOX)
    command = cloud_setting(clock, BOX, MODEL_ARGS, include_tto=True, server_id=9)
    delivery.observe_cloud_profile(command, SESSION, BOX)
    clock.step(2)
    ack = build_frame(
        f"<Result>ACK</Result><Rdt>{clock.stamp()}</Rdt><Reason>Setting</Reason>"
    )
    delivery.observe_box_profile(ack.encode(), SESSION, BOX)


@pytest.fixture(name="confirmed")
def _confirmed_archive(database):
    path, insert = database
    _exchange(insert, 0, 14800012)
    _exchange(insert, 10, 14800013)
    return path


async def test_plain_restore_gates_polls_and_reserves_new_counters(confirmed, database):
    """Unconfirmed later commands raise the counters but cannot prove a layout."""
    _, insert = database
    _exchange(insert, 20, 14800018, confirmed=False)
    clock = _clock()
    delivery, queue = _delivery(confirmed, clock)
    _fresh(delivery, clock)
    assert delivery.profile_status(BOX).profile is None
    assert not delivery.valid_local_poll(_poll().encode(), BOX)
    assert queue.admit("tbl_box_prms", "MODE", 0, device_id=BOX, require_profile=True)[0] is None

    assert await delivery.restore_archived_control(BOX)
    status = delivery.profile_status(BOX)
    assert status.reason == "ready" and status.profile == MODEL and status.include_tto
    counters = json.loads(confirmed.with_name("counters.json").read_text(encoding="utf-8"))
    assert counters["devices"][BOX] == {"msg_id": 14800018, "id_set": int(BASE.timestamp()) + 21}
    assert not delivery.valid_local_poll(_poll(OTHER_BOX).encode(), BOX)
    assert not delivery.valid_local_poll(_poll().replace("234", "235").encode(), BOX)
    assert not delivery.valid_local_poll(poll().encode(), BOX)
    assert delivery.valid_local_poll(_poll().encode(), BOX)
    assert delivery.observe_box_profile(_table(clock), SESSION, BOX) == 1200000 + clock.count

    admitted, _ = queue.admit("tbl_box_prms", "MODE", 0, device_id=BOX, require_profile=True)
    assert admitted is not None
    selected, = await delivery.deliver_pending(BOX, SESSION)
    raw = delivery.build_local_frame(selected, SESSION)
    delivery.bind_local_wire(selected, raw, SESSION)
    fields = native_frame_fields(raw)
    assert fields is not None and fields["ID_Device"] == BOX
    assert fields["ID"] == "14800019" and int(fields["ID_Set"]) > int(BASE.timestamp()) + 21
    assert {"ver", "TTO_P", "TTO_E"} <= fields.keys()
    reply = build_frame(
        f'<Result>ACK</Result><Reason>Setting</Reason><ID>{fields["ID"]}</ID>'
        f'<ID_Set>{fields["ID_Set"]}</ID_Set>'
    ).encode()
    assert delivery.local_protocol_reply(reply, SESSION) == {"result": "ACK", "reason": "Setting"}
    assert delivery.acknowledge("tbl_box_prms", "MODE", SESSION)
    assert not queue.get_pending(device_id=BOX)


@pytest.mark.parametrize("case", [
    "missing", "empty", "no_second_ack", "repeated_id", "disabled", "counters", "profile",
])
async def test_plain_restore_requires_independent_receipts_and_durable_counters(database, case):
    """No successful publication without a complete and persistable proof."""
    path, insert = database
    if case == "missing":
        path = path.with_name("missing.db")
    elif case != "empty":
        _exchange(insert, 0, 14800012)
        msg_id = 14800012 if case == "repeated_id" else 14800013
        _exchange(insert, 10, msg_id, confirmed=case != "no_second_ack")
    clock = _clock()
    delivery, queue = _delivery(path, clock, enabled=case != "disabled")
    if case in {"counters", "profile"}:
        path.with_name(f"{case}.json").mkdir()
    _fresh(delivery, clock)
    assert not await delivery.restore_archived_control(BOX)
    assert delivery.profile_status(BOX).profile is None
    assert not delivery.valid_local_poll(_poll().encode(), BOX)
    assert queue.admit("tbl_box_prms", "MODE", 0, device_id=BOX, require_profile=True)[0] is None


@pytest.mark.parametrize("case", ["stale", "duplicate"])
async def test_plain_archive_never_replaces_fresh_box_observations(confirmed, case):
    """Neither an old backlog nor one repeated table establishes liveness."""
    clock = _clock()
    delivery, _ = _delivery(confirmed, clock)
    duplicate = _table(clock)
    for _ in range(8):
        raw = duplicate if case == "duplicate" else _table(clock, offset=-1800)
        delivery.observe_box_profile(raw, SESSION, BOX)
    delivery.observe_box_profile(_poll().encode(), SESSION, BOX)
    assert not await delivery.restore_archived_control(BOX)
    assert delivery.profile_status(BOX).profile is None


@pytest.mark.parametrize("case", ["expiry", "firmware", "versioned_table", "cloud_layout"])
async def test_plain_admission_revoked_before_serialization(confirmed, case):
    """Never send a queued write across loss of eligibility."""
    clock = _clock()
    delivery, queue = _delivery(confirmed, clock)
    delivery.observe_box_profile(_table(clock, firmware=FW_A), SESSION, BOX)
    _fresh(delivery, clock)
    assert await delivery.restore_archived_control(BOX)
    admitted, _ = queue.admit("tbl_box_prms", "MODE", 0, device_id=BOX, require_profile=True)
    assert admitted is not None
    selected, = await delivery.deliver_pending(BOX, SESSION)
    if case == "expiry":
        clock.step(901)
    elif case == "firmware":
        delivery.observe_box_profile(_table(clock, firmware=FW_B), SESSION, BOX)
    elif case == "versioned_table":
        delivery.observe_box_profile(observation(clock, BOX, MODEL_ARGS), SESSION, BOX)
    else:
        cloud = cloud_setting(clock, BOX, MODEL_ARGS, include_tto=False, server_id=9)
        delivery.observe_cloud_profile(cloud, SESSION, BOX)
    assert delivery.profile_status(BOX).profile is None
    with pytest.raises(ValueError):
        delivery.build_local_frame(selected, SESSION)
    assert not delivery.valid_local_poll(_poll().encode(), BOX)
    assert not queue.get_pending(device_id=BOX)


async def test_plain_restart_rechecks_fresh_box_before_using_saved_profile(confirmed):
    """A retained enrollment alone never opens the poll gate after restart."""
    clock = _clock()
    delivery, _ = _delivery(confirmed, clock)
    _fresh(delivery, clock)
    assert await delivery.restore_archived_control(BOX)
    assert confirmed.with_name("profile.json").is_file()
    restarted, _ = _delivery(confirmed, clock)
    assert restarted.profile_status(BOX).profile is None
    assert not restarted.valid_local_poll(_poll().encode(), BOX)
    _fresh(restarted, clock)
    assert restarted.profile_status(BOX).profile == MODEL
    assert restarted.valid_local_poll(_poll().encode(), BOX)
    assert restarted.next_msg_id(BOX) == 14800014


async def test_plain_firmware_change_requires_two_new_cloud_confirmations(database):
    """Earlier live receipts must never count toward a different firmware generation."""
    path, _ = database
    clock = _clock()
    delivery, _ = _delivery(path, clock)
    delivery.observe_box_profile(_table(clock, firmware=FW_A), SESSION, BOX)
    _fresh(delivery, clock)
    _live_exchange(delivery, clock)
    _live_exchange(delivery, clock)
    assert delivery.profile_status(BOX).profile == MODEL
    delivery.observe_box_profile(_table(clock, firmware=FW_B), SESSION, BOX)
    _fresh(delivery, clock)
    assert not await delivery.restore_archived_control(BOX)
    _live_exchange(delivery, clock)
    assert delivery.profile_status(BOX).profile is None
    _live_exchange(delivery, clock)
    assert delivery.profile_status(BOX).profile == MODEL


async def test_failed_live_counter_save_invalidates_profile_and_retains_high_water(confirmed, monkeypatch):
    """A failed counter update cannot let the next local command reuse a Cloud ID."""
    clock = _clock()
    delivery, queue = _delivery(confirmed, clock)
    _fresh(delivery, clock)
    assert await delivery.restore_archived_control(BOX)
    raw = setting(second=31, msg_id=14800014)
    ident = int(BASE.timestamp()) + 31

    def fail_store(*_args):
        raise ValueError("counter snapshot unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(delivery, "_store_counters", fail_store)
        delivery.observe_cloud_profile(raw.encode(), SESSION, BOX)
        delivery.begin_cloud_setting(
            BOX, "tbl_box_prms", "MODE", 1, raw, msg_id=14800014, id_set=ident, session_id=SESSION,
        )
    assert delivery.profile_status(BOX).profile is None
    assert queue.admit("tbl_box_prms", "MODE", 0, device_id=BOX, require_profile=True)[0] is None
    delivery.observe_msg_id(14800013, BOX)
    restored, _ = _delivery(confirmed, clock)
    assert restored.next_msg_id(BOX) == 14800015
    assert restored.next_id_set(BOX) > ident
    _fresh(restored, clock)
    assert not await restored.restore_archived_control(BOX)
