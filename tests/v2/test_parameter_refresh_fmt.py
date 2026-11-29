"""Keep formatting lifecycle readback aligned with observed BOX state."""
# pylint: disable=missing-function-docstring
from unittest.mock import Mock

from parameter_refresh import ParameterReadbackRefresh


START = 1_800_000_000.0


def fmt_off(suffix="", kind="Factory"):
    return {"Reason": "Table", "TblName": "tbl_events", "Type": kind,
            "Content": f"FMT off [0-Standard (OFF)]{suffix}"}


def test_fmt_off_retires_on_and_late_old_ack_does_not_rearm():
    clock = Mock(return_value=START)
    readback = ParameterReadbackRefresh(clock=clock)
    readback.note_ack("tbl_batt_prms", "FMT_ON", 1, box_time=(1, START))
    readback.observe(fmt_off(" End (Load:548W, PV:0W)"), box_time=(1, START + 8))
    readback.note_ack("tbl_batt_prms", "FMT_ON", "1.0", box_time=(1, START + 3))
    clock.return_value += 360
    assert not readback.is_due()


def test_fmt_off_retires_inflight_readback_without_touching_other_fields(caplog):
    caplog.set_level("INFO", logger="parameter_refresh")
    clock = Mock(return_value=START)
    readback = ParameterReadbackRefresh(clock=clock)
    readback.note_ack("tbl_batt_prms", "FMT_ON", 1, box_time=(1, START))
    readback.note_ack("tbl_batt_prms", "BAT_CI", 75, box_time=(1, START))
    clock.return_value += 360
    assert readback.is_due()
    assert readback.mark_sent()
    readback.observe(fmt_off(" (Load:548W, PV:0W)"), box_time=(1, START + 361))
    assert readback.response_deadline_for("tbl_batt_prms", "FMT_ON", 1, box_epoch=1) is None
    assert readback.response_deadline_for("tbl_batt_prms", "BAT_CI", 75, box_epoch=1) == clock.return_value + 120
    assert [record.readback_outcome for record in caplog.records] == ["superseded"]


def test_fmt_off_cannot_cancel_newer_on_or_invalid_event():
    clock = Mock(return_value=START)
    readback = ParameterReadbackRefresh(clock=clock)
    readback.observe(fmt_off(), box_time=(1, START + 8))
    readback.note_ack("tbl_batt_prms", "FMT_ON", 1, box_time=(1, START + 12))
    for stamp, suffix, kind in ((8, " End", "Factory"), (12, "", "Factory"),
                                 (13, " Endangered", "Factory"), (14, " End", "Setting")):
        readback.observe(fmt_off(suffix, kind), box_time=(1, START + stamp))
    clock.return_value += 360
    assert readback.is_due()


def test_fmt_off_setting_supersedes_on_and_keeps_off_readback():
    clock = Mock(return_value=START)
    readback = ParameterReadbackRefresh(clock=clock)
    readback.note_ack("tbl_batt_prms", "FMT_ON", 1, box_time=(1, START))
    event = {"Reason": "Table", "TblName": "tbl_events", "Type": "Setting",
             "Content": "Remotely : tbl_batt_prms / FMT_ON: [1]->[0]"}
    readback.observe(event, box_time=(1, START + 8))
    readback.note_ack("tbl_batt_prms", "FMT_ON", 1, box_time=(1, START + 3))
    clock.return_value += 360
    assert readback.mark_sent()
    assert readback.response_deadline_for("tbl_batt_prms", "FMT_ON", 0, box_epoch=1) == clock.return_value + 120
