"""Age limits for native Box measurement frames awaiting Cloud replay."""

from datetime import datetime

import pytest

from protocol.frame import build_frame
from proxy import history_replay


def measurement(stamp: str, table: str = "tbl_ac_in") -> bytes:
    """Build an independently CRC-valid native measurement."""
    return build_frame(
        f"<TblName>{table}</TblName><ID_Set>1</ID_Set><DT>{stamp}</DT>"
        "<Reason>Table</Reason><ID_Device>1234567890</ID_Device><WR>317</WR>"
    ).encode()


def at(stamp: str) -> float:
    """Resolve a test anchor independently of the process timezone."""
    return datetime.fromisoformat(stamp).timestamp()


@pytest.mark.parametrize(("stamp", "expired"), [
    ("2026-11-29 18:59:59", True),
    ("2026-11-29 19:00:00", False),
    ("2026-11-29 19:00:01", False),
    ("2026-11-29T18:00:00+00:00", False),
    ("2026-11-29T12:59:59-05:00", True),
    ("2026-11-29T22:55:00+01:00", False),
])
def test_history_age_uses_device_time_and_keeps_the_exact_cutoff(stamp, expired):
    """Consider Prague local timestamps and retain the offset on aware timestamps."""
    now = at("2026-11-29T21:00:00+00:00")
    assert history_replay.is_expired_history(measurement(stamp), now=now) is expired


def test_history_age_only_expires_a_repeated_dst_hour_when_both_folds_are_old():
    """Use the later possible instant if the Box omitted the offset."""
    frame = measurement("2026-10-25 02:30:00")
    assert not history_replay.is_expired_history(frame, now=at("2026-10-25T04:00:00+00:00"))
    assert not history_replay.is_expired_history(frame, now=at("2026-10-25T04:30:00+00:00"))
    assert history_replay.is_expired_history(frame, now=at("2026-10-25T04:30:01+00:00"))


@pytest.mark.parametrize("stamp", [
    "1970-01-01 00:01:00", "2026-03-29 02:30:00", "2026-11-20", "invalid",
])
def test_history_age_preserves_unusable_native_timestamps(stamp):
    """Missing wall times, RTC reset values and incomplete times do not prove age."""
    assert not history_replay.is_expired_history(measurement(stamp), now=at("2026-11-29T21:00:00+00:00"))


def test_history_age_preserves_invalid_envelopes_and_existing_admission():
    """Age trimming applies only to admitted native archive tables with a useful clock."""
    now = at("2026-11-29T21:00:00+00:00")
    old = "2026-11-29 00:00:00"
    assert not history_replay.is_expired_history(measurement(old, table="tbl_actual"), now=now)
    assert not history_replay.is_expired_history(measurement(old).replace(b"317", b"318"), now=now)
    assert history_replay.history_device(measurement(old)) == "1234567890"
    assert history_replay.history_device(measurement("1970-01-01 00:01:00")) == "1234567890"
    assert history_replay.history_device(measurement("invalid")) is None
