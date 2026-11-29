"""Exercise live measurement attribution with native wire frames."""
# pylint: disable=missing-function-docstring

import pytest

from protocol.frame import build_frame
from proxy.live_measurement_ack import LiveMeasurementAck

DEVICE = "1234567890"
TOKEN = (DEVICE, 42, 0)


def frame(body):
    return build_frame(body).encode()


MEASUREMENT = frame(
    "<TblName>tbl_actual</TblName><ID_Set>18</ID_Set>"
    f"<ID_Device>{DEVICE}</ID_Device><Reason>Table</Reason>"
    "<DT>2026-11-29 21:00:05</DT>"
)
POLL = frame(f"<Result>IsNewSet</Result><ID_Device>{DEVICE}</ID_Device>")
ACK = frame("<Result>ACK</Result>")
GET_ACTUAL_ACK = frame("<Result>ACK</Result><ToDo>GetActual</ToDo>")
NACK = frame("<Result>NACK</Result><ToDo>OneMore</ToDo>")
END = frame("<Result>END</Result>")
SETTING = frame("<Reason>Setting</Reason><TblItem>SA</TblItem><NewValue>1</NewValue>")
BAD_CRC = ACK.replace(b"<Result>ACK", b"<Result>NACK")


def candidate(raw):
    return TOKEN if raw == MEASUREMENT else None


@pytest.fixture(name="tracker")
def make_tracker():
    return LiveMeasurementAck()


@pytest.mark.parametrize("reply", [ACK, GET_ACTUAL_ACK])
def test_matching_reply_returns_token_only_once(tracker, reply):
    assert tracker.note_reply(reply) is None
    tracker.note_forwarded([MEASUREMENT], candidate)
    assert tracker.note_reply(reply) == TOKEN
    assert tracker.note_reply(reply) is None


@pytest.mark.parametrize("coalesced", [False, True])
def test_overlapping_requests_invalidate_whole_group_until_drained(tracker, coalesced):
    if coalesced:
        tracker.note_forwarded([POLL, MEASUREMENT], candidate)
    else:
        tracker.note_forwarded([POLL], None)
        tracker.note_forwarded([MEASUREMENT], candidate)
    assert tracker.note_reply(END) is None
    assert tracker.note_reply(ACK) is None
    tracker.note_forwarded([MEASUREMENT], candidate)
    assert tracker.note_reply(ACK) == TOKEN


def test_non_candidate_outbound_frames_still_occupy_reply_slots(tracker):
    tracker.note_forwarded([MEASUREMENT], None)
    tracker.note_forwarded([MEASUREMENT], candidate)
    assert tracker.note_reply(ACK) is None
    assert tracker.note_reply(ACK) is None


@pytest.mark.parametrize("ambiguous_request", [ACK, BAD_CRC])
def test_ambiguous_box_frame_cannot_be_bypassed(tracker, ambiguous_request):
    tracker.note_forwarded([ambiguous_request], None)
    tracker.note_forwarded([MEASUREMENT], candidate)
    assert tracker.note_reply(ACK) is None


@pytest.mark.parametrize("reply", [NACK, END, BAD_CRC, SETTING,
                                   frame("<Result>ACK</Result><ToDo>GetAll</ToDo>")])
def test_other_replies_do_not_confirm_measurement(tracker, reply):
    tracker.note_forwarded([MEASUREMENT], candidate)
    assert tracker.note_reply(reply) is None
    assert tracker.note_reply(ACK) is None


def test_ambiguous_setting_does_not_prematurely_drain_group(tracker):
    tracker.note_forwarded([POLL], None)
    assert tracker.note_reply(SETTING) is None
    tracker.note_forwarded([MEASUREMENT], candidate)
    assert tracker.note_reply(ACK) is None
    assert tracker.note_reply(ACK) is None


def test_verified_setting_answers_poll_but_box_receipt_still_waits_for_reply(tracker):
    setting = frame(
        f"<Reason>Setting</Reason><ID_Device>{DEVICE}</ID_Device>"
        "<TblName>tbl_box_prms</TblName><TblItem>MODE</TblItem><NewValue>2</NewValue>"
    )
    receipt = frame("<Result>ACK</Result><Reason>Setting</Reason><Rdt>2026-11-29 21:00:03</Rdt>")
    tracker.note_forwarded([POLL], None)
    assert tracker.note_reply(setting) is None
    tracker.note_forwarded([receipt], None)
    assert tracker.note_reply(ACK) is None
    tracker.note_forwarded([MEASUREMENT], candidate)
    assert tracker.note_reply(ACK) == TOKEN


def test_weather_reply_clears_only_an_attributable_weather_poll(tracker):
    weather_poll = frame(f"<Result>IsNewWeather</Result><ID_Device>{DEVICE}</ID_Device>")
    weather = frame("<Result>Weather</Result><Humidity>60</Humidity>")
    tracker.note_forwarded([weather_poll], None)
    assert tracker.note_reply(weather) is None
    tracker.note_forwarded([MEASUREMENT], candidate)
    assert tracker.note_reply(ACK) == TOKEN

    tracker.note_forwarded([POLL], None)
    assert tracker.note_reply(weather) is None
    tracker.note_forwarded([MEASUREMENT], candidate)
    assert tracker.note_reply(ACK) is None


def test_distinct_connections_cannot_match_each_others_acks(tracker):
    other = type(tracker)()
    tracker.note_forwarded([MEASUREMENT], candidate)
    assert other.note_reply(ACK) is None
    assert tracker.note_reply(ACK) == TOKEN


def test_overflow_disables_attribution_for_that_connection(tracker):
    tracker.note_forwarded([POLL] * 2000, None)
    for _ in range(2000):
        assert tracker.note_reply(END) is None
    tracker.note_forwarded([MEASUREMENT], candidate)
    assert tracker.note_reply(ACK) is None
