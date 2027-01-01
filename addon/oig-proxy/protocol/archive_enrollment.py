"""Recover same-Box outbound evidence from the local legacy frame archive."""

from __future__ import annotations

from base64 import b64decode
from binascii import Error as Base64Error
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from ipaddress import ip_address
from pathlib import Path
import sqlite3
import xml.etree.ElementTree as ET  # nosec B405

from .ver_profile import (
    BOX_POLL_RESULTS, VerProfile, _FIRMWARE_ID, _MAX_CLOCK_ADVANCE, _SESSION_WINDOW,
    _SETTING_REPLY_ECHOES, _Sample, _Wire, _future_cloud_timestamp, _parse,
    _receipt_fields, _setting_layout, confirmed_profile, is_plain_poll, is_timer_ack,
    recent_protocol_timestamp, setting_counters, setting_event_stamp,
)

_ARCHIVE_DAYS = 7
_MAX_ROWS = 250_000
_MAX_FRAME_BYTES = 65_536
_BOX_DIRECTION = "box_to_cloud"
_OFFLINE_DIRECTION = "box_to_proxy"
_INBOUND = {_BOX_DIRECTION, _OFFLINE_DIRECTION}
_CLOUD_DIRECTION = "cloud_to_box"
_OUTBOUND = {_CLOUD_DIRECTION, "proxy_to_box"}
_DIRECTIONS = _INBOUND | _OUTBOUND
_REASON_TAG = b"<Reason"
_RESULT_TAG = b"<Result"
_LEGACY_WEATHER_HEADER = b"<Frame><Reason>Weather</Reason><Result>Weather</Result>"


@dataclass(frozen=True)
class ArchiveEnrollment:
    """An accepted outbound layout and both observed outbound counter maxima."""

    include_tto: bool
    msg_id: int
    id_set: int
    accepted_at: float
    firmware: str | None = None
    profile: VerProfile | None = None


@dataclass(frozen=True)
class _Packet:
    capture_time: float
    conn_id: int
    wire: _Wire
    row_id: int


@dataclass(frozen=True)
class _MatchedSetting:
    enrollment: ArchiveEnrollment
    ack_order: tuple[float, int]


@dataclass(frozen=True)
class _FirmwareReport:
    order: tuple[float, int]
    value: str


@dataclass(frozen=True)
class _EnrollmentBox:
    device_id: str
    profile: VerProfile | None
    clock_offset: float

    def matches_native(self, wire: _Wire) -> bool:
        if self.profile is None:
            return wire.ver is None
        return wire.matches(self.profile)


@dataclass
class _Bracket:
    ack: _Packet
    cloud_conn_id: int | None = None
    setting: _Packet | None = None
    event: _Packet | None = None

    def accepts_cloud(self, packet: _Packet) -> bool:
        """A separate cloud response consumes the pending poll or timer exchange."""
        if self.event is not None and packet.wire.fields.get("Reason") != "Setting":
            return False
        return packet.conn_id != self.ack.conn_id and self.cloud_conn_id in (None, packet.conn_id)

    def receipt_stamp(self, setting: _Packet) -> float | None:
        """A timer is not an identity. Use the distinct dated BOX event instead."""
        if self.event is not None:
            return setting_event_stamp(
                setting.wire, self.event.wire, setting.capture_time, self.event.capture_time,
            )
        return recent_protocol_timestamp(self.ack.wire.fields.get("Rdt", ""), self.ack.capture_time)


@dataclass(frozen=True)
class _CaptureRow:  # pylint: disable=too-many-instance-attributes
    row_id: int
    stamp: str
    device: str | None
    raw: str | None
    encoded: str | None
    direction: str | None
    task: int | None
    peer: str | None
    length: int | None


@lru_cache(maxsize=512)
def _valid_peer(peer: object) -> bool:
    if not isinstance(peer, str) or len(peer) > 100:
        return False
    address, separator, port = peer.rpartition(":")
    if not separator or not port.isascii() or not port.isdecimal() or not 0 < int(port) <= 65535:
        return False
    try:
        ip_address(address)
    except ValueError:
        return False
    return True


def _raw_bytes(raw: object, encoded: object, length: object) -> bytes | None:
    try:
        if encoded is not None:
            if not isinstance(encoded, str) or len(encoded) > 2 * _MAX_FRAME_BYTES:
                return None
            wire = b64decode(encoded, validate=True)
        elif isinstance(raw, str) and len(raw) <= _MAX_FRAME_BYTES:
            wire = raw.encode()
        else:
            return None
    except (Base64Error, UnicodeError, ValueError):
        return None
    if len(wire) > _MAX_FRAME_BYTES or (length is not None and length != len(wire)):
        return None
    return wire


def _capture_time(stamp: object) -> float | None:
    if not isinstance(stamp, str):
        return None
    try:
        parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _complete_frame(data: bytes | None) -> bool:
    if data is None:
        return False
    return data.startswith(b"<Frame>") and data.rstrip(b"\r\n").endswith(b"</Frame>")


def _may_hide_setting(data: bytes | None) -> bool:
    """Classify an unparsed outbound frame without trusting counters from it."""
    if data is None or not _complete_frame(data) or b"<!DOCTYPE" in data:
        return True
    if _REASON_TAG not in data:
        return False
    try:
        # Weather can be well-formed XML with repeated native fields.
        frame = ET.fromstring(data)  # nosec B314
    except ET.ParseError:
        # Legacy Weather also embeds broken XML in Bin. Its exact header
        # supplies the only Reason and Result, leaving no Setting to recover.
        return not (
            data.startswith(_LEGACY_WEATHER_HEADER)
            and data.count(_REASON_TAG) == 1
            and data.count(_RESULT_TAG) == 1
        )
    return any(node.tag == "Reason" and (len(node) or (node.text or "").strip() == "Setting")
               for node in frame)


def _ack_times_match(setting: _Packet, ack: _Packet, box_clock_offset: float) -> bool:
    cloud_time = setting.wire.fields.get("TSec", "")
    tsec = recent_protocol_timestamp(cloud_time, setting.capture_time, utc=True)
    rdt = recent_protocol_timestamp(ack.wire.fields.get("Rdt", ""), ack.capture_time + box_clock_offset)
    if rdt is None:
        return False
    if tsec is None:
        future_tsec = _future_cloud_timestamp(cloud_time, setting.capture_time, box_clock_offset)
        if future_tsec is None or not -2 <= rdt - future_tsec <= _SESSION_WINDOW:
            return False
        tsec = setting.capture_time
    earliest = max(tsec, setting.capture_time) if box_clock_offset > 0 else tsec
    return setting.capture_time - tsec <= _SESSION_WINDOW and rdt - box_clock_offset >= earliest - 2


def _ack_receipt_matches(setting: _Packet, ack: _Packet) -> bool:
    receipt = _receipt_fields(ack.wire)
    return bool(
        receipt is not None
        and 0 <= ack.capture_time - setting.capture_time <= _SESSION_WINDOW
        and all(
            name not in receipt or receipt[name] == setting.wire.fields.get(field)
            for name, field in _SETTING_REPLY_ECHOES.items()
        )
    )


def _matched_times(setting: _Packet, bracket: _Bracket, offset: float) -> bool:
    if bracket.event is not None:
        tsec = recent_protocol_timestamp(
            setting.wire.fields.get("TSec", ""), setting.capture_time, utc=True,
        )
        return tsec is not None and setting.capture_time - tsec <= _SESSION_WINDOW
    return _ack_times_match(setting, bracket.ack, 0.0) or (
        offset > 0 and _ack_times_match(setting, bracket.ack, offset)
    )


def _can_interleave(direction: str, packet: _Packet, event: _Packet) -> bool:
    """Only allow normal table traffic and the cloud END after the timer ACK."""
    fields = packet.wire.fields
    if fields.get("Reason") == "Setting":
        return False
    result = fields.get("Result")
    if direction == _BOX_DIRECTION:
        return (packet.conn_id == event.conn_id and result is None
                and fields.get("Reason") == "Table" and bool(fields.get("TblName")))
    return (packet.conn_id != event.conn_id
            and (result == "ACK" or (direction == _CLOUD_DIRECTION and result == "END")))


def _firmware_table_time(source: str, capture_time: float, box_clock_offset: float) -> float | None:
    stamp = recent_protocol_timestamp(source, capture_time)
    if stamp is not None or box_clock_offset <= 0:
        return stamp
    shifted = recent_protocol_timestamp(source, capture_time + box_clock_offset)
    return shifted - box_clock_offset if shifted is not None else None


def _reported_firmware(
    row: _CaptureRow, capture_time: float, box: _EnrollmentBox,
) -> _FirmwareReport | None:
    if row.direction not in _INBOUND or row.device not in (box.device_id, None, "unknown"):
        return None
    if row.encoded is None and (not isinstance(row.raw, str)
                                or ("<Fw" not in row.raw and "<SW" not in row.raw)):
        return None
    data = _raw_bytes(row.raw, row.encoded, row.length)
    wire = (_parse(data, allow_repeated_identity=True)
            if data is not None and (b"<Fw" in data or b"<SW" in data) else None)
    if wire is None or wire.fields.get("ID_Device") != box.device_id or not box.matches_native(wire):
        return None
    fields = wire.fields
    stamp: float | None = capture_time
    if fields.get("Result") == "IsNewFW":
        value = fields.get("Fw", "")
    elif fields.get("TblName") == "tbl_box_prms" and fields.get("Reason") == "Table":
        stamp = _firmware_table_time(fields.get("DT", ""), capture_time, box.clock_offset)
        value = fields.get("SW", "")
    else:
        return None
    if stamp is None or not _FIRMWARE_ID.fullmatch(value):
        return None
    return _FirmwareReport((min(stamp, capture_time), row.row_id), value)


class _PlainEvidence:
    """Keep cloud receipts separate from attempts on a CRC-only BOX transport."""

    def __init__(self) -> None:
        self.attempts: list[_Wire] = []
        self.confirmed: dict[int, _Sample] = {}
        self.receipts: set[float] = set()
        self.latest_ack = 0.0
        self.conflict = False

    def record(self, wire: _Wire) -> None:
        # Keep only the values needed by matches(), not entire archived payloads.
        self.attempts.append(replace(wire, fields={}))

    def confirm(self, setting: _Packet, bracket: _Bracket) -> VerProfile | None:
        msg_id = int(setting.wire.fields["ID"])
        stamp = bracket.receipt_stamp(setting)
        if stamp is None or stamp in self.receipts or msg_id in self.confirmed:
            return None
        self.receipts.add(stamp)
        self.latest_ack = max(self.latest_ack, bracket.ack.capture_time)
        self.confirmed[msg_id] = _Sample(setting.wire, setting.capture_time, None)
        profile, self.conflict = confirmed_profile(list(self.confirmed.values()), self.attempts)
        return profile


class _Scan:  # pylint: disable=too-few-public-methods
    """Walk backward so any later candidate or missing evidence fences recovery."""

    def __init__(self, box: _EnrollmentBox) -> None:
        self.box = box
        self.brackets: dict[str, _Bracket] = {}
        self.events: dict[str, _Packet] = {}
        self.layouts: set[bool] = set()
        self.high_water = (0, 0)
        self.contradiction = False
        self.plain = _PlainEvidence()

    def _observe_outbound(self, wire: _Wire) -> None:
        """Account for every exact later outbound Setting, including unconfirmed attempts."""
        layout = _setting_layout(wire)
        counters = setting_counters(wire.fields)
        if layout is None or counters is None or not self._outbound_matches(wire):
            self.contradiction = True
            return
        self.layouts.add(layout)
        self.high_water = max(self.high_water[0], counters[0]), max(self.high_water[1], counters[1])

    def _outbound_matches(self, wire: _Wire) -> bool:
        if self.box.profile is None:
            self.plain.record(wire)
            return True
        return wire.matches(self.box.profile)

    def observe_row(self, row: _CaptureRow, capture_time: float) -> _MatchedSetting | None:
        """Classify one capture record and inspect bytes where they can affect proof."""
        direction = row.direction
        endpoint = row.peer if _valid_peer(row.peer) else None
        own_capture = row.device in (self.box.device_id, None, "unknown")
        wire = self._read_wire(row, endpoint, own_capture)
        if direction is None or wire is None:
            self._break_bracket(endpoint, own_capture)
            return None
        if (direction in _OUTBOUND and wire.fields.get("ID_Device") == self.box.device_id
                and wire.fields.get("Reason") == "Setting"):
            self._timer_command_boundary(endpoint)
            self._observe_outbound(wire)
            if not own_capture or len(self.layouts) > 1:
                self.contradiction = True
        if endpoint is None or not isinstance(row.task, int) or row.task <= 0:
            self._break_bracket(endpoint, own_capture)
            return None
        return self._observe(endpoint, direction, _Packet(capture_time, row.task, wire, row.row_id))

    def _read_wire(self, row: _CaptureRow, endpoint: str | None, own_capture: bool) -> _Wire | None:
        direction = row.direction
        if direction is None or direction not in _DIRECTIONS:
            self.contradiction = own_capture
            return None
        if direction in _INBOUND and not own_capture:
            return None
        data = _raw_bytes(row.raw, row.encoded, row.length)
        if self.box.profile is None and direction in _INBOUND:
            return self._plain_capture(data, direction)
        if direction == _OFFLINE_DIRECTION:
            return None
        has_reason_tag = data is not None and _REASON_TAG in data
        if not self._should_parse(direction, endpoint, data, has_reason_tag):
            if direction in _OUTBOUND and own_capture and not _complete_frame(data):
                self.contradiction = True
            return None
        wire = _parse(data, allow_repeated_identity=direction == _BOX_DIRECTION) if data else None
        if wire is None and direction in _OUTBOUND and own_capture and _may_hide_setting(data):
            self.contradiction = True
        return wire

    def _plain_capture(self, data: bytes | None, direction: str) -> _Wire | None:
        # Offline frames can contradict the transport but cannot prove delivery.
        wire = _parse(data, allow_repeated_identity=True) if data else None
        if wire is None or wire.ver is not None:
            self.contradiction = True
            return None
        self._reject_replayed_event(wire)
        return wire if direction == _BOX_DIRECTION else None

    def _timer_command_boundary(self, peer: str | None) -> None:
        """A later BOX event can also result from this write on another socket."""
        if self.box.profile is not None:
            return
        self.events.clear()
        for owner, bracket in tuple(self.brackets.items()):
            if owner != peer and bracket.event is not None and bracket.setting is None:
                del self.brackets[owner]

    def _reject_replayed_event(self, wire: _Wire) -> None:
        """Reverse scan reached a copy of the proposed proof before the timer ACK."""
        if wire.fields.get("TblName") != "tbl_events" or wire.fields.get("Type") != "Setting":
            return
        for peer, bracket in tuple(self.brackets.items()):
            if bracket.event is not None and bracket.event.wire == wire:
                del self.brackets[peer]

    def _should_parse(
        self, direction: str, peer: str | None, data: bytes | None, has_reason_tag: bool,
    ) -> bool:
        if self._watching_bracket(peer):
            return True
        if direction in _OUTBOUND:
            return has_reason_tag
        return data is not None and has_reason_tag and _RESULT_TAG in data

    def _watching_bracket(self, peer: str | None) -> bool:
        if peer is None:
            return bool(self.events or self.brackets)
        return peer in self.brackets or peer in self.events

    def _break_bracket(self, peer: str | None, own_capture: bool) -> None:
        if peer is None:
            if own_capture:
                self.brackets.clear()
                self.events.clear()
        else:
            self.brackets.pop(peer, None)
            self.events.pop(peer, None)

    def _event_after_ack(self, peer: str, direction: str, packet: _Packet) -> _Packet | None:
        """Walk backward from a BOX Setting event to one preceding timer ACK."""
        if self.box.profile is not None:
            return None
        event = self.events.pop(peer, None)
        fields = packet.wire.fields
        if fields.get("ID_Device", self.box.device_id) != self.box.device_id:
            return None
        if (direction == _BOX_DIRECTION and fields.get("TblName") == "tbl_events"
                and fields.get("Type") == "Setting"):
            self.events[peer] = packet
            return None
        if event is None or not 0 <= event.capture_time - packet.capture_time <= _SESSION_WINDOW:
            return None
        if direction == _BOX_DIRECTION and packet.conn_id == event.conn_id and is_timer_ack(packet.wire):
            return event
        if _can_interleave(direction, packet, event):
            self.events[peer] = event
        return None

    def _observe(self, peer: str, direction: str, packet: _Packet) -> _MatchedSetting | None:
        event = self._event_after_ack(peer, direction, packet)
        wire = packet.wire
        fields = wire.fields
        result = fields.get("Result")
        receipt = _receipt_fields(wire)
        candidate = self.brackets.get(peer)
        outside = candidate is not None and not (
            0 <= candidate.ack.capture_time - packet.capture_time <= _SESSION_WINDOW
        )
        identity = fields.get("ID_Device")
        if outside or identity not in (self.box.device_id, None):
            self.brackets.pop(peer, None)
            candidate = None
        if result in {"END", "NACK"} or identity not in (self.box.device_id, None):
            self.brackets.pop(peer, None)
        elif (direction == _BOX_DIRECTION and result == "ACK"
              and receipt is not None and receipt.get("Reason") == "Setting"):
            self.brackets.pop(peer, None)
            if wire.ver is None or self.box.matches_native(wire):
                self.brackets[peer] = _Bracket(packet, event=event)
        elif candidate is not None:
            return self._continue(peer, direction, packet, candidate)
        return None

    def _ack_matches(self, setting: _Packet, bracket: _Bracket) -> bool:
        return (_ack_receipt_matches(setting, bracket.ack)
                and _matched_times(setting, bracket, self.box.clock_offset))

    def _continue(
        self, peer: str, direction: str, packet: _Packet, bracket: _Bracket
    ) -> _MatchedSetting | None:
        fields = packet.wire.fields
        if direction == _CLOUD_DIRECTION:
            if not bracket.accepts_cloud(packet):
                self.brackets.pop(peer, None)
                return None
            bracket.cloud_conn_id = packet.conn_id
        if direction in _OUTBOUND and fields.get("Reason") == "Setting":
            if (direction != _CLOUD_DIRECTION or bracket.setting is not None
                    or fields.get("ID_Device") != self.box.device_id
                    or not self._ack_matches(packet, bracket)):
                self.brackets.pop(peer, None)
            else:
                bracket.setting = packet
        elif direction == _BOX_DIRECTION:
            changed_model = packet.wire.ver is not None and not self.box.matches_native(packet.wire)
            if packet.conn_id != bracket.ack.conn_id or changed_model:
                self.brackets.pop(peer, None)
            elif fields.get("Result") in BOX_POLL_RESULTS:
                self.brackets.pop(peer, None)
                return self._complete(packet, bracket)
        return None

    def _complete(self, poll: _Packet, bracket: _Bracket) -> _MatchedSetting | None:
        setting = bracket.setting
        if (setting is None or poll.wire.fields.get("ID_Device") != self.box.device_id
                or not 0 <= setting.capture_time - poll.capture_time <= _SESSION_WINDOW
                or len(self.layouts) != 1):
            return None
        profile = None
        accepted_at = bracket.ack.capture_time
        if self.box.profile is None:
            if not is_plain_poll(poll.wire, self.box.device_id):
                return None
            profile = self.plain.confirm(setting, bracket)
            self.contradiction = self.plain.conflict
            if profile is None:
                return None
            accepted_at = self.plain.latest_ack
        elif not self.box.matches_native(poll.wire):
            return None
        # Fence firmware changes from the oldest receipt needed for this proof.
        return _MatchedSetting(
            ArchiveEnrollment(next(iter(self.layouts)), *self.high_water, accepted_at, profile=profile),
            (bracket.ack.capture_time, bracket.ack.row_id),
        )


_READ = """
SELECT id, ts, device_id, raw, raw_b64, direction, conn_id, peer, length
FROM frames
WHERE id <= (
    SELECT max(id) FROM frames WHERE ts < ? AND ts >= ?
)
ORDER BY id DESC LIMIT ?
"""


def _contiguous_rows(
    rows: sqlite3.Cursor, start: float, cutoff: float,
) -> Iterator[tuple[_CaptureRow, float]]:
    previous = None
    for fields in rows:
        row = _CaptureRow(*fields)
        at = _capture_time(row.stamp)
        if ((previous is not None and row.row_id != previous - 1)
                or at is None or not start <= at < cutoff):
            break
        previous = row.row_id
        yield row, at


def _with_firmware(
    match: _MatchedSetting, reports: list[_FirmwareReport],
    preceding: Iterator[tuple[_CaptureRow, float]], archive: _Scan,
) -> ArchiveEnrollment | None:
    prior = max((report for report in reports if report.order <= match.ack_order),
                key=lambda report: report.order, default=None)
    later = {report.value for report in reports if report.order > match.ack_order}
    if len(later) > 1:
        return None
    for row, at in preceding:
        if prior is not None and at < prior.order[0]:
            break
        report = _reported_firmware(row, at, archive.box)
        if report is None:
            continue
        if report.order > match.ack_order:
            later.add(report.value)
        elif prior is None or report.order > prior.order:
            prior = report
    if len(later) > 1:
        return None
    if prior is None:
        return match.enrollment
    if later and prior.value not in later:
        return None
    return replace(match.enrollment, firmware=prior.value)


def _scan_rows(
    rows: sqlite3.Cursor, archive: _Scan, start: float, cutoff: float
) -> ArchiveEnrollment | None:
    captures = _contiguous_rows(rows, start, cutoff)
    reports = []
    for row, at in captures:
        report = _reported_firmware(row, at, archive.box)
        if report is not None:
            reports.append(report)
        evidence = archive.observe_row(row, at)
        if archive.contradiction:
            break
        if evidence is not None:
            return _with_firmware(evidence, reports, captures, archive)
    return None


def scan_archive_enrollment(
    path: str | Path, device_id: str, profile: VerProfile, *, cutoff: float,
) -> ArchiveEnrollment | None:
    """Recover accepted outbound settings with the standard Box timestamp window."""
    return scan_archive_enrollment_with_clock(
        path, device_id, profile, cutoff=cutoff, box_clock_offset=0.0,
    )


def scan_archive_enrollment_with_clock(
    path: str | Path, device_id: str, profile: VerProfile | None, *, cutoff: float, box_clock_offset: float,
) -> ArchiveEnrollment | None:
    """Scan a bounded read-only SQLite snapshot before the exclusive UTC cutoff.

    Legacy capture stores the Box IP and port in both directions. Task IDs
    identify a pipe, so the Box poll and ACK must share a task while the
    intervening Cloud Setting must use one different Cloud task.
    The offset comes from current, independently qualified Box frames.
    A missing profile selects the CRC-only BOX path, requiring independent
    confirmed Cloud Settings instead of an already qualified BOX profile.
    """
    try:
        end = datetime.fromtimestamp(cutoff, timezone.utc).replace(microsecond=0)
        start = end - timedelta(days=_ARCHIVE_DAYS)
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as connection:
            cursor = connection.execute(_READ, (end.isoformat(), start.isoformat(), _MAX_ROWS))
            offset = box_clock_offset if 0 < box_clock_offset <= _MAX_CLOCK_ADVANCE else 0.0
            box = _EnrollmentBox(device_id, profile, offset)
            return _scan_rows(cursor, _Scan(box), start.timestamp(), end.timestamp())
    except (sqlite3.Error, OSError, ValueError, OverflowError):
        return None
