"""Requalify a previously confirmed BOX after loss of connectivity."""

from unittest.mock import Mock

import pytest

from twin.delivery import TwinDelivery
from twin.state import TwinQueue

from protocol.ver_profile import VerProfile
from tests.v2.test_wire_profile_qualification import (
    BOX_A, BOX_B, FW_A, FW_B, Clock, box_proof, cloud_setting, cloud_transaction, learner, native, native_poll,
    observation,
)

ORIGINAL = (44, 0x7BFC)
ROTATED = (44, 0xFEC0)


def confirmed(clock, path, *, tto=True):
    """Use a real Setting/receipt pair to establish the outbound layout."""
    profiles = learner(clock, state_path=path)
    box_proof(profiles, clock, BOX_A, ORIGINAL, FW_A)
    cloud_transaction(profiles, clock, BOX_A, ORIGINAL, include_tto=tto)
    assert profiles.status(BOX_A).profile == VerProfile(*ORIGINAL)
    return profiles


@pytest.mark.parametrize("tto", [False, True])
@pytest.mark.parametrize("restart", [False, True])
def test_isolated_mismatch_requires_new_native_proof_without_another_cloud_command(tmp_path, tto, restart):
    """Never use the old proof epoch or a single poll as recovery evidence."""
    clock = Clock()
    path = tmp_path / "wire.json"
    profiles = confirmed(clock, path, tto=tto)
    before = profiles.status(BOX_A)
    clock.step(901)
    assert profiles.status(BOX_A).reason == "box_evidence_stale"
    profiles.observe_box(native_poll(BOX_A, ROTATED, 1), "after-outage")
    assert profiles.status(BOX_A).profile is None
    assert profiles.status(BOX_A).epoch > before.epoch
    if restart:
        profiles = learner(clock, state_path=path)
    box_proof(profiles, clock, BOX_A, ORIGINAL, FW_A, samples=5)
    assert profiles.status(BOX_A).profile is None
    profiles.observe_box(observation(clock, BOX_A, ORIGINAL), "fresh")
    recovered = profiles.status(BOX_A)
    assert recovered.profile == before.profile
    assert recovered.include_tto is tto


@pytest.mark.parametrize("conflict", ["firmware", "cloud_model", "cloud_layout"])
def test_conflicting_context_cannot_recover_from_old_layout(tmp_path, conflict):
    """Contrary evidence fences the persisted layout even after restart."""
    path = tmp_path / "wire.json"
    clock = Clock()
    profiles = confirmed(clock, path)
    if conflict == "firmware":
        profiles.observe_box(observation(clock, BOX_A, ORIGINAL, firmware=FW_B), "changed")
    elif conflict == "cloud_layout":
        cloud_transaction(profiles, clock, BOX_A, ORIGINAL, ack=False, include_tto=False)
    else:
        profiles.observe_box(native_poll(BOX_A, ORIGINAL, 1), "cloud")
        profiles.observe_cloud(cloud_setting(clock, BOX_A, ROTATED, include_tto=True, server_id=9), "cloud")
    for instance in (profiles, learner(clock, state_path=path)):
        box_proof(instance, clock, BOX_A, ORIGINAL, FW_A)
        assert instance.status(BOX_A).profile is None
        assert instance.archive_basis(BOX_A) is None


def test_recovery_is_per_device_and_mixed_frames_never_qualify(tmp_path):
    """No executable profile while live BOX evidence disagrees."""
    clock = Clock()
    profiles = confirmed(clock, tmp_path / "wire.json")
    box_proof(profiles, clock, BOX_B, ORIGINAL, FW_A)
    assert profiles.status(BOX_B).profile is None
    for model in (ROTATED, ORIGINAL) * 5:
        profiles.observe_box(observation(clock, BOX_A, model), "mixed")
        assert profiles.status(BOX_A).profile is None


@pytest.mark.parametrize("tto", [False, True])
@pytest.mark.parametrize("restart", [False, True])
def test_same_box_recovers_after_rotation_from_new_independent_frames(tmp_path, tto, restart):
    """Reuse the accepted layout, never the outdated checksum or prior frame evidence."""
    clock = Clock()
    path = tmp_path / "wire.json"
    profiles = confirmed(clock, path, tto=tto)
    clock.step(901)
    profiles.observe_box(native_poll(BOX_A, ROTATED, 2), "new-poll")
    assert profiles.status(BOX_A).profile is None
    if restart:
        profiles = learner(clock, state_path=path)
    box_proof(profiles, clock, BOX_A, ROTATED, FW_A, samples=5)
    last = observation(clock, BOX_A, ROTATED)
    profiles.observe_box(last.replace(b"<Sample>", b"<SamplX>"), "bad-crc")
    assert profiles.status(BOX_A).profile is None
    profiles.observe_box(last, "sixth")
    current = profiles.status(BOX_A)
    assert current.profile == VerProfile(*ROTATED)
    assert current.include_tto is tto

    restored = learner(clock, state_path=path)
    assert restored.status(BOX_A).profile is None
    box_proof(restored, clock, BOX_A, ROTATED, None)
    assert restored.status(BOX_A).profile == current.profile
    assert restored.status(BOX_A).include_tto is tto


def test_rotation_does_not_transfer_a_known_firmware_binding_to_another_firmware(tmp_path):
    """A subsequent firmware mismatch revokes the persisted layout."""
    clock = Clock()
    path = tmp_path / "wire.json"
    profiles = confirmed(clock, path)
    box_proof(profiles, clock, BOX_A, ROTATED, FW_B)
    assert profiles.status(BOX_A).profile is None
    restarted = learner(clock, state_path=path)
    box_proof(restarted, clock, BOX_A, ROTATED, FW_B)
    assert restarted.status(BOX_A).profile is None


def test_late_contradictory_cloud_setting_fences_rotation(tmp_path):
    """Do not restore from BOX traffic after a contradictory Cloud frame."""
    clock = Clock()
    path = tmp_path / "wire.json"
    profiles = confirmed(clock, path)
    box_proof(profiles, clock, BOX_A, ROTATED, FW_A, samples=4)
    profiles.observe_box(native_poll(BOX_A, ROTATED, 3), "cloud")
    profiles.observe_cloud(cloud_setting(clock, BOX_A, ORIGINAL, include_tto=True, server_id=9), "cloud")
    box_proof(profiles, clock, BOX_A, ROTATED, FW_A)
    assert profiles.status(BOX_A).profile is None
    assert profiles.archive_basis(BOX_A) is None


def test_recovery_rejects_backfill_dated_before_drift(tmp_path):
    """Delayed pre-outage tables are not evidence of the post-outage state."""
    clock = Clock()
    profiles = confirmed(clock, tmp_path / "wire.json")
    clock.step(800)
    profiles.observe_box(native_poll(BOX_A, ROTATED, 1), "reset")
    for _ in range(6):
        profiles.observe_box(observation(clock, BOX_A, ROTATED, offset=-700, firmware=FW_A), "backfill")
    assert profiles.status(BOX_A).profile is None
    box_proof(profiles, clock, BOX_A, ROTATED, FW_A)
    assert profiles.status(BOX_A).profile == VerProfile(*ROTATED)


@pytest.mark.parametrize("source", ["poll", "cloud"])
def test_conflicting_input_before_third_frame_blocks_recovery(tmp_path, source):
    """Cover disagreement before a candidate can be identified."""
    clock = Clock()
    path = tmp_path / "wire.json"
    profiles = confirmed(clock, path)
    profiles.observe_box(native_poll(BOX_A, ROTATED, 1), "reset")
    box_proof(profiles, clock, BOX_A, ROTATED, FW_A, samples=2)
    if source == "poll":
        profiles.observe_box(native_poll(BOX_A, ORIGINAL, 2), "contradiction")
    else:
        profiles.observe_box(native_poll(BOX_A, ROTATED, 2), "cloud")
        profiles.observe_cloud(cloud_setting(clock, BOX_A, ORIGINAL, include_tto=True, server_id=9), "cloud")
    box_proof(profiles, clock, BOX_A, ROTATED, FW_A, samples=4)
    assert profiles.status(BOX_A).profile is None
    if source == "cloud":
        restarted = learner(clock, state_path=path)
        box_proof(restarted, clock, BOX_A, ROTATED, FW_A)
        assert restarted.status(BOX_A).profile is None


def test_failed_rotation_commit_does_not_expose_unstored_profile(tmp_path, monkeypatch):
    """Neither native revalidation nor a competing live ACK can bypass a failed commit."""
    clock = Clock()
    path = tmp_path / "wire.json"
    profiles = confirmed(clock, path)
    original_state = path.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr("os.replace", _fail_replace)
        box_proof(profiles, clock, BOX_A, ROTATED, FW_A)
        assert profiles.status(BOX_A).profile is None
        cloud_transaction(profiles, clock, BOX_A, ROTATED)
        assert profiles.status(BOX_A).profile is None
        assert path.read_bytes() == original_state
    profiles.observe_box(observation(clock, BOX_A, ROTATED), "retry")
    assert profiles.status(BOX_A).profile == VerProfile(*ROTATED)


def _fail_replace(*_args):
    raise OSError("read-only storage")


def test_rotation_keeps_working_for_boxes_without_firmware_reports(tmp_path):
    """Do not introduce a mandatory firmware field for a BOX that never reported it."""
    clock = Clock()
    profiles = learner(clock, state_path=tmp_path / "wire.json")
    box_proof(profiles, clock, BOX_A, ORIGINAL, None)
    cloud_transaction(profiles, clock, BOX_A, ORIGINAL, include_tto=False)
    box_proof(profiles, clock, BOX_A, ROTATED, None)
    status = profiles.status(BOX_A)
    assert status.profile == VerProfile(*ROTATED)
    assert not status.include_tto


def test_new_profile_waits_for_matching_known_firmware(tmp_path):
    """One subsequent fresh firmware table completes recovery without a new Setting."""
    clock = Clock()
    profiles = confirmed(clock, tmp_path / "wire.json")
    box_proof(profiles, clock, BOX_A, ROTATED, None)
    assert profiles.status(BOX_A).profile is None
    profiles.observe_box(observation(clock, BOX_A, ROTATED, firmware=FW_A), "firmware")
    assert profiles.status(BOX_A).profile == VerProfile(*ROTATED)


def test_recovery_releases_only_new_requests_and_preserves_counters(tmp_path):
    """Exercise the actual delivery admission path across profile changes."""
    clock = Clock()
    queue = TwinQueue()
    results = []
    delivery = TwinDelivery(queue, Mock(), on_result=results.append, counter_state_path=tmp_path / "counters.json")
    delivery._profiles = confirmed(clock, tmp_path / "wire.json")  # pylint: disable=protected-access
    delivery.observe_box_profile(observation(clock, BOX_A, ORIGINAL), "before", BOX_A)
    delivery.observe_msg_id(12500004, BOX_A)
    old = queue.enqueue("tbl_box_prms", "MODE", 0, audit_id="old", device_id=BOX_A, require_profile=True)
    assert old is not None
    delivery.observe_box_profile(native_poll(BOX_A, ROTATED, 1), "reset", BOX_A)
    assert queue.enqueue("tbl_box_prms", "MODE", 0, audit_id="blocked", device_id=BOX_A, require_profile=True) is None
    assert [(event["audit_id"], event["reason"]) for event in results] == [
        ("old", "profile_epoch_changed"), ("blocked", "profile_unready"),
    ]
    for index in range(6):
        raw = observation(clock, BOX_A, ROTATED, firmware=FW_A if index == 0 else None)
        delivery.observe_box_profile(raw, "recovery", BOX_A)
    assert delivery.profile_status(BOX_A).profile == VerProfile(*ROTATED)
    assert not queue.get_pending(device_id=BOX_A)
    new = queue.enqueue("tbl_box_prms", "MODE", 1, audit_id="new", device_id=BOX_A, require_profile=True)
    assert new is not None and new.profile_epoch != old.profile_epoch
    assert delivery.next_msg_id(BOX_A) == 12500005


@pytest.mark.parametrize("interruption", ["restart", "mixed_table", "other_device"])
def test_unresolved_cloud_evidence_cannot_be_lost(tmp_path, interruption):
    """Mixed telemetry and registry writes must not erase a conflicting Setting."""
    clock = Clock()
    path = tmp_path / "wire.json"
    profiles = confirmed(clock, path)
    profiles.observe_box(native_poll(BOX_A, ROTATED, 1), "reset")
    box_proof(profiles, clock, BOX_A, ROTATED, FW_A, samples=2)
    profiles.observe_box(native_poll(BOX_A, ROTATED, 2), "cloud")
    profiles.observe_cloud(cloud_setting(clock, BOX_A, ORIGINAL, include_tto=True, server_id=9), "cloud")
    if interruption == "mixed_table":
        profiles.observe_box(observation(clock, BOX_A, ORIGINAL), "mixed")
    else:
        if interruption == "other_device":
            box_proof(profiles, clock, BOX_B, ORIGINAL, FW_B)
            cloud_transaction(profiles, clock, BOX_B, ORIGINAL)
        profiles = learner(clock, state_path=path)
    box_proof(profiles, clock, BOX_A, ROTATED, FW_A, samples=12)
    profiles.observe_box(observation(clock, BOX_A, ROTATED, firmware=FW_A), "last-fw")
    assert profiles.status(BOX_A).profile is None
    assert profiles.archive_basis(BOX_A) is None
    if interruption == "other_device":
        box_proof(profiles, clock, BOX_B, ORIGINAL, FW_B)
        assert profiles.status(BOX_B).profile == VerProfile(*ORIGINAL)


@pytest.mark.parametrize("model", [ORIGINAL, ROTATED])
def test_consistent_early_cloud_evidence_preserves_previous_confirmation(tmp_path, model):
    """Matching evidence can be resolved without another live command."""
    clock = Clock()
    path = tmp_path / "wire.json"
    confirmed(clock, path)
    profiles = learner(clock, state_path=path)
    box_proof(profiles, clock, BOX_A, model, FW_A, samples=2)
    profiles.observe_box(native_poll(BOX_A, model, 2), "cloud")
    profiles.observe_cloud(cloud_setting(clock, BOX_A, model, include_tto=True, server_id=9), "cloud")
    box_proof(profiles, clock, BOX_A, model, FW_A, samples=4)
    assert profiles.status(BOX_A).profile == VerProfile(*model)
    restarted = learner(clock, state_path=path)
    box_proof(restarted, clock, BOX_A, model, FW_A)
    assert restarted.status(BOX_A).profile == VerProfile(*model)


def test_matching_firmware_poll_finishes_qualified_rotation(tmp_path):
    """A fresh firmware poll on the dated flow completes the pending proof."""
    clock = Clock()
    profiles = confirmed(clock, tmp_path / "wire.json")
    box_proof(profiles, clock, BOX_A, ROTATED, None, samples=5)
    profiles.observe_box(observation(clock, BOX_A, ROTATED), "last")
    assert profiles.status(BOX_A).profile is None
    fw = native(f"<Result>IsNewFW</Result><ID_Device>{BOX_A}</ID_Device><Fw>{FW_A}</Fw>", ROTATED)
    profiles.observe_box(fw, "unrelated")
    assert profiles.status(BOX_A).profile is None
    profiles.observe_box(fw, "last")
    assert profiles.status(BOX_A).profile == VerProfile(*ROTATED)
