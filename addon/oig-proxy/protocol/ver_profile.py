"""Passive per-device qualification of the OIG Setting wire profile."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import lru_cache
import json
import logging
from math import ceil
import os
from pathlib import Path
import re
import tempfile
import time
import xml.etree.ElementTree as ET  # nosec B405
from zoneinfo import ZoneInfo

from .crc import _crc16_table, crc16_modbus
from .frame import MAX_FRAME_BYTES
from .parser import matches_remote_setting

_MAX_AGE = 900
_SESSION_WINDOW = 60
_MAX_CLOCK_ADVANCE = 300
_CLOCK_SAMPLE_SPAN = (10, 120)
_CLOCK_SAMPLE_SPREAD = 5
_CLOUD_CLOCK_DIFFERENCE = 20
_CLOUD_CLOCK_ROUNDTRIP = 10
_CLOUD_CLOCK_ORDER = ("Result", "Time", "UTCTime", "CRC")
_MAX_DEVICES = 128
_CRC_PERIOD = 32_767
_LOCAL_ZONE = ZoneInfo("Europe/Prague")
BOX_POLL_RESULTS = frozenset({"IsNewFW", "IsNewSet", "IsNewWeather"})
_DEVICE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
_FIRMWARE_ID = re.compile(r"[!-~]{1,64}")
_TAIL = re.compile(rb"(?:(<ver>)([0-9]{1,5})</ver>)?<CRC>([0-9]{1,5})</CRC></Frame>$")
_SETTING_HEAD = (
    "ID", "ID_Device", "ID_Set", "ID_SubD", "DT", "NewValue", "Confirm", "TblName",
    "TblItem",
)
_SETTING_TAIL = ("ID_Server", "mytimediff", "Reason", "TSec", "ver", "CRC")
_SETTING_WITH_TTO = _SETTING_HEAD + ("TTO_P", "TTO_E") + _SETTING_TAIL
_SETTING_WITHOUT_TTO = _SETTING_HEAD + _SETTING_TAIL
_SETTING_CONSTANTS = {"ID_SubD": "0", "Confirm": "New", "ID_Server": "9", "mytimediff": "0"}
_SETTING_REPLY_ECHOES = {
    "ID": "ID", "ID_Set": "ID_Set", "TblName": "TblName", "TblItem": "TblItem", "ToDo": "TblItem",
}
_COMBINED_ACTUAL_ORDER = (
    "Result", "Rdt", "Reason", "TblName", "ID_Set", "DT", "Reason", "ID_Device",
    "ENBL", "VIZ", "Temp", "Humid", "ACO_P", "FV_P1", "FV_P2", "ACI_WR", "ACI_WS", "ACI_WT",
    "BAT_P", "FV_PROC", "BAT_C", "MSC_SELF", "STAT", "FV_AD", "FVE_PROD", "INFLOW", "LOAD", "MAXFG",
    "STATX", "ACINB_WR", "ACINB_WS", "ACINB_WT", "ACO_PR", "ACO_PS", "ACO_PT", "ver", "CRC",
)
_COMBINED_RECEIPT_TAGS = ("Result", "Rdt", "ID_Device", "ver", "CRC")
_POLL_ACTUAL_HEADERS = {
    "IsNewSet": ("Result", "ID_Device", "Lat"),
    "IsNewFW": ("Result", "ID_Device", "Fw", "Up"),
    "IsNewWeather": ("Result", "ID_Device", "Geobaseid", "LoadedOn"),
}
_ATTACHED_ACTUAL_HEADER = ("TblName", "ID_Set", "DT", "Reason", "ID_Device")
_LOGGER = logging.getLogger(__name__)


def _linear_apply(columns: tuple[int, ...], state: int) -> int:
    value = 0
    while state:
        bit = state & -state
        value ^= columns[bit.bit_length() - 1]
        state ^= bit
    return value


@lru_cache(maxsize=64)
def _advance_columns(count: int) -> tuple[int, ...]:
    if count == 0:
        return tuple(1 << i for i in range(16))
    half = _advance_columns(count // 2)
    squared = tuple(_linear_apply(half, column) for column in half)
    if count % 2:
        table = _crc16_table()
        return tuple((state >> 8) ^ table[state & 255] for state in squared)
    return squared


@dataclass(frozen=True)
class VerProfile:
    """A canonical zero-byte CRC advance followed by a fixed XOR."""

    zero_count: int
    xor_key: int

    def __post_init__(self) -> None:
        if not (0 <= self.zero_count < _CRC_PERIOD and 0 <= self.xor_key <= 65535):
            raise ValueError("ver profile is outside the canonical CRC family")

    def compute(self, prefix: bytes) -> int:
        return self._state_value(crc16_modbus(prefix))

    def _state_value(self, state: int) -> int:
        return _linear_apply(_advance_columns(self.zero_count), state) ^ self.xor_key


@dataclass(frozen=True)
class ProfileStatus:
    profile: VerProfile | None
    reason: str
    epoch: int
    include_tto: bool = True
    plain: bool = False


@dataclass(frozen=True)
class _Wire:
    fields: dict[str, str]
    state: int | None
    ver: int | None
    order: tuple[str, ...]
    combined_actual: bool = False

    def matches(self, profile: VerProfile) -> bool:
        return self.state is not None and self.ver == profile._state_value(self.state)


def _parse(raw: bytes, *, allow_repeated_identity: bool) -> _Wire | None:
    raw = raw.rstrip(b"\r\n")
    if len(raw) > MAX_FRAME_BYTES or not raw.startswith(b"<Frame>") or b"<!DOCTYPE" in raw:
        return None
    tail = _TAIL.search(raw)
    if tail is None:
        return None
    crc_at = tail.start(3) - len(b"<CRC>")
    if crc16_modbus(raw[7:crc_at]) != int(tail[3]):
        return None
    try:
        # The bounded native frame starts at the root and permits no DTD.
        frame = ET.fromstring(raw)  # nosec B314
    except ET.ParseError:
        return None
    order = tuple(node.tag for node in frame)
    # In this legacy frame the first Reason belongs to the receipt and the
    # second Reason belongs to the actual table. Other duplicate Reasons are invalid.
    combined_actual = (
        order == _COMBINED_ACTUAL_ORDER and frame[0].text == "ACK" and frame[2].text == "Setting"
        and frame[3].text == "tbl_actual" and frame[6].text == "Table"
        and _DEVICE_ID.fullmatch(frame[7].text or "") is not None
    )
    fields: dict[str, str] = {}
    for node in frame:
        value = node.text or ""
        if node.tag in fields and not (
            (allow_repeated_identity and node.tag == "ID_Device" and fields[node.tag] == value)
            or (combined_actual and node.tag == "Reason")
        ):
            return None
        if len(node) or node.attrib:
            return None
        fields[node.tag] = value
    if frame.tag != "Frame" or frame.attrib:
        return None
    if tail[1] is None:
        return _Wire(fields, None, None, order) if "ver" not in fields else None
    ver = int(tail[2])
    if ver > 65535 or fields.get("ver") != tail[2].decode("ascii"):
        return None
    return _Wire(fields, crc16_modbus(raw[7:tail.start(1)]), ver, order, combined_actual)


def _receipt_fields(wire: _Wire) -> dict[str, str] | None:
    if wire.fields.get("Result") not in {"ACK", "NACK"}:
        return None
    if not wire.combined_actual:
        return wire.fields
    return {**{tag: wire.fields[tag] for tag in _COMBINED_RECEIPT_TAGS}, "Reason": "Setting"}


def native_frame_fields(raw: bytes, *, allow_repeated_identity: bool = True) -> dict[str, str] | None:
    """Decode an exact CRC-valid native frame for transport classification."""
    wire = _parse(raw, allow_repeated_identity=allow_repeated_identity)
    return wire.fields if wire is not None else None


def native_receipt_fields(raw: bytes) -> dict[str, str] | None:
    """Read receipt fields from CRC-valid native bytes, excluding attached telemetry."""
    wire = _parse(raw, allow_repeated_identity=False)
    return _receipt_fields(wire) if wire is not None else None


def native_frame_identity(raw: bytes) -> str | None:
    """Return a native identity only after validating the complete frame."""
    fields = native_frame_fields(raw)
    device_id = fields.get("ID_Device") if fields is not None else None
    return device_id if device_id and _DEVICE_ID.fullmatch(device_id) else None


def _has_setting_poll_envelope(wire: _Wire, *, allow_standalone: bool = False) -> bool:
    identities = wire.order.count("ID_Device")
    if allow_standalone and identities == 1:
        return True
    fields = wire.fields
    poll_header = _POLL_ACTUAL_HEADERS.get(fields.get("Result", ""))
    if poll_header is None or wire.ver is None:
        return False
    header = poll_header + _ATTACHED_ACTUAL_HEADER
    return (
        wire.order[:len(header)] == header and identities == 2
        and _DEVICE_ID.fullmatch(fields["ID_Device"]) is not None
        and fields["TblName"] == "tbl_actual" and fields["Reason"] == "Table"
        and bool(fields["DT"]) and _positive_counter(fields["ID_Set"]) is not None
    )


def native_combined_setting_poll(raw: bytes) -> dict[str, str] | None:
    """Read an observed IsNew header and attached Actual sharing one Box identity."""
    wire = _parse(raw, allow_repeated_identity=True)
    return wire.fields if wire is not None and _has_setting_poll_envelope(wire) else None


def is_plain_poll(wire: _Wire, device_id: str) -> bool:
    """Only accept standalone legacy polls in the observed field order."""
    header = _POLL_ACTUAL_HEADERS.get(wire.fields.get("Result", ""))
    return (header is not None and wire.order == header + ("CRC",)
            and wire.fields.get("ID_Device") == device_id and wire.ver is None
            and all(wire.fields[key] for key in header))


def qualified_poll(raw: bytes, device_id: str, status: ProfileStatus) -> bool:
    """Match the exact poll transport qualified for this device."""
    if status.profile is None:
        return False
    if not status.plain:
        return matches_setting_poll(raw, device_id, status.profile)
    wire = _parse(raw, allow_repeated_identity=False)
    return wire is not None and is_plain_poll(wire, device_id)


def matches_setting_poll(raw: bytes, device_id: str, profile: VerProfile) -> bool:
    """Accept only an exact native poll carrying the selected ver profile."""
    wire = _parse(raw, allow_repeated_identity=True)
    return (wire is not None and wire.fields.get("Result") in BOX_POLL_RESULTS
            and wire.fields.get("ID_Device") == device_id and wire.matches(profile)
            and _has_setting_poll_envelope(wire, allow_standalone=True))


def parse_setting_reply(raw: bytes, device_id: str, profile: VerProfile) -> dict[str, str] | None:
    """Validate a flat native response and its exact checksums before correlation."""
    wire = _parse(raw, allow_repeated_identity=False)
    if wire is None or wire.fields.get("ID_Device", device_id) != device_id:
        return None
    if wire.fields["Result"] == "ACK" and wire.ver is not None and not wire.matches(profile):
        return None
    return _receipt_fields(wire)


def _protocol_stamps(value: str, utc: bool = False, *, naive_only: bool = False) -> set[float]:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        try:
            parsed = datetime.strptime(value, "%d.%m.%Y %H:%M:%S")
        except ValueError:
            return set()
    try:
        if parsed.tzinfo is not None:
            stamps = set() if naive_only else {parsed.timestamp()}
        elif utc:
            stamps = {parsed.replace(tzinfo=timezone.utc).timestamp()}
        else:
            stamps = set()
            for fold in (0, 1):
                stamp = parsed.replace(tzinfo=_LOCAL_ZONE, fold=fold).timestamp()
                if datetime.fromtimestamp(stamp, _LOCAL_ZONE).replace(tzinfo=None) == parsed:
                    stamps.add(stamp)
    except (OSError, OverflowError, ValueError):
        return set()
    return stamps


def _unique_stamp(stamps: set[float], earliest: float, latest: float) -> float | None:
    valid = [stamp for stamp in stamps if earliest <= stamp <= latest]
    return valid[0] if len(valid) == 1 else None


def recent_protocol_timestamp(value: str, now: float, utc: bool = False) -> float | None:
    """Resolve a recent native timestamp on the protocol clock."""
    return _unique_stamp(_protocol_stamps(value, utc), now - _MAX_AGE, now + 2)


def _future_cloud_timestamp(value: str, captured_at: float, box_clock_offset: float) -> float | None:
    """Resolve a future UTC stamp consistent with independently qualified BOX time."""
    if not 0 < box_clock_offset <= _MAX_CLOCK_ADVANCE:
        return None
    stamp = _unique_stamp(_protocol_stamps(value, utc=True), captured_at + 3,
                          captured_at + _MAX_CLOCK_ADVANCE)
    if stamp is not None and abs(stamp - captured_at - box_clock_offset) <= _CLOUD_CLOCK_DIFFERENCE:
        return stamp
    return None


def _positive_counter(value: str) -> int | None:
    return (int(value) or None) if len(value) <= 19 and value.isascii() and value.isdecimal() else None


@dataclass(frozen=True)
class _Sample:
    wire: _Wire
    at: float
    session: str | None

    def matches(self, profile: VerProfile) -> bool:
        return self.wire.matches(profile)


@dataclass(frozen=True)
class _Pending:
    sample: _Sample
    received: float
    epoch: int
    include_tto: bool
    future_cloud_stamp: float | None = None


def _identify(samples: list[_Sample]) -> tuple[VerProfile | None, bool]:
    """Return the unique operator or whether the observations are inconsistent."""
    states = {sample.wire.state: sample.wire.ver for sample in samples}
    if len(states) < len({(sample.wire.state, sample.wire.ver) for sample in samples}):
        return None, True
    anchor = samples[0].wire
    if anchor.state is None or anchor.ver is None:
        return None, True
    for state, value in states.items():
        if state is None or value is None:
            return None, True
        delta = anchor.state ^ state
        if delta not in (0, 0xC001):
            break
        if delta != anchor.ver ^ value:
            return None, True
    else:
        return None, False
    target = anchor.ver ^ value
    table = _crc16_table()
    survivors = []
    for count in range(_CRC_PERIOD):
        if delta == target:
            profile = VerProfile(count, anchor.ver ^ _linear_apply(_advance_columns(count), anchor.state))
            if all(sample.matches(profile) for sample in samples):
                survivors.append(profile)
        delta = (delta >> 8) ^ table[delta & 255]
    if len(survivors) == 1:
        return survivors[0], False
    return None, not survivors


@dataclass(frozen=True)
class _Enrollment:
    profile: VerProfile
    firmware: str | None
    include_tto: bool
    plain: bool = False

    def record(self) -> dict[str, object]:
        data: dict[str, object] = {
            "N": self.profile.zero_count, "K": self.profile.xor_key,
            "firmware": self.firmware, "include_tto": self.include_tto,
        }
        if self.plain:
            data["plain"] = True
        return data


@dataclass(frozen=True)
class _ClockReading:
    received: float
    source: float
    counter: int

    @property
    def advance(self) -> float:
        return self.source - self.received


@dataclass(frozen=True)
class _CloudClockReading:
    poll: _Sample
    received: float
    source: float
    wall_bias: float

    @property
    def advance(self) -> float:
        return self.source - self.received


@dataclass
class _PlainProof:
    """Legacy tables witness identity and freshness only, never the outbound profile."""

    attempts: list[_Wire] = field(default_factory=list)
    confirmed: dict[float, _Sample] = field(default_factory=dict)
    latest_poll: float | None = None
    # A timer ACK cannot disambiguate concurrent commands to the same BOX.
    timer_candidate: _Pending | None = None

    def accepts(self, profile: VerProfile, layout: bool) -> bool:
        return all(wire.matches(profile) and _setting_layout(wire) == layout for wire in self.attempts)

    def fresh(self, samples: deque[_Sample], now: float) -> bool:
        if self.latest_poll is None or not 0 <= now - self.latest_poll <= _MAX_AGE:
            return False
        return len({int(s.wire.fields["ID_Set"]) for s in samples if -2 <= now - s.at <= _MAX_AGE}) >= 6


@dataclass
class _DeviceProof:
    epoch: int = 0
    candidate: VerProfile | None = None
    basis: frozenset[int] = frozenset()
    firmware: _Sample | None = None
    samples: deque[_Sample] = field(default_factory=lambda: deque(maxlen=256))
    early_polls: deque[_Sample] = field(default_factory=lambda: deque(maxlen=256))
    early_settings: deque[_Sample] = field(default_factory=lambda: deque(maxlen=256))
    seen: dict[tuple[int, int, float], float] = field(default_factory=dict)
    latest_box: float = 0
    cutoff: float = 0
    ready: bool = False
    ever_ready: bool = False
    ambiguous_layout: bool = False
    block: str = "waiting_for_box"
    clock_offset: float = 0.0
    clock_epoch: int = 0
    clock_readings: deque[_ClockReading] = field(default_factory=lambda: deque(maxlen=3))
    clock_step_back: bool = False
    readback_source_floor: float = 0.0
    cloud_clock_readings: deque[_CloudClockReading] = field(default_factory=lambda: deque(maxlen=2))
    cloud_clock_polls: dict[tuple[int, int], float] = field(default_factory=dict)
    cloud_wall_bias: float | None = None
    future_cloud_highwater: float = 0.0
    live_cloud_seen: bool = False
    plain: _PlainProof | None = None


@dataclass
class _Flow:
    device_id: str
    occupied: bool = False
    quarantined: bool = False
    last_native: _Sample | None = None
    last_dated: _Sample | None = None
    firmware_poll: _Sample | None = None
    pending: _Pending | None = None
    clock_poll: tuple[_Sample, float] | None = None
    clock_poll_used: bool = False
    plain_poll: float | None = None
    awaiting_event: _Pending | None = None


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate profile registry key")
    return result


def _setting_layout(wire: _Wire) -> bool | None:
    """Identify a wire layout only when its fixed fields match the serializer."""
    if any(wire.fields.get(tag) != value for tag, value in _SETTING_CONSTANTS.items()):
        return None
    if wire.order == _SETTING_WITHOUT_TTO:
        return False
    if wire.order == _SETTING_WITH_TTO and wire.fields["TTO_P"] == wire.fields["TTO_E"] == "0,000":
        return True
    return None


def setting_counters(fields: dict[str, str]) -> tuple[int, int] | None:
    """Validate the two outbound Setting counters before retaining evidence."""
    msg_id = fields.get("ID", "")
    id_set = fields.get("ID_Set", "")
    for value, maximum in ((msg_id, 2**31 - 1), (id_set, 9_999_999_999)):
        if not (value.isascii() and value.isdecimal() and len(value) <= 10
                and 0 < int(value) <= maximum):
            return None
    return int(msg_id), int(id_set)


def confirmed_profile(
    samples: list[_Sample], attempts: list[_Wire],
) -> tuple[VerProfile | None, bool]:
    """Qualify only independent acknowledged commands. Attempts can only veto."""
    distinct = {int(s.wire.fields["ID"]): s for s in samples}
    if len(distinct) < 2:
        return None, False
    profile, conflict = _identify(list(distinct.values()))
    if profile is not None and any(not attempt.matches(profile) for attempt in attempts):
        return None, True
    return profile, conflict


def is_timer_ack(wire: _Wire) -> bool:
    """A legacy timer receipt identifies neither the command nor its time."""
    return wire.order == tuple(wire.fields) and is_timer_receipt(wire.fields)


def is_timer_receipt(fields: dict[str, str]) -> bool:
    """Recognize the exact ordered timer-only envelope after native frame validation."""
    return (tuple(fields) == ("Result", "Reason", "Tmr", "CRC")
            and fields["Result"] == "ACK" and fields["Reason"] == "Setting"
            and _positive_counter(fields["Tmr"]) is not None)


def setting_event_stamp(setting: _Wire, event: _Wire, sent: float, received: float) -> float | None:
    """Correlate a CRC-only BOX event using the command's local DT, not its later UTC send time."""
    fields = event.fields
    command = setting.fields
    if (event.ver is not None or not _plain_table(event) or fields["TblName"] != "tbl_events"
            or fields.get("Type") != "Setting" or fields["ID_Device"] != command["ID_Device"]
            or not 0 <= received - sent <= _SESSION_WINDOW):
        return None
    if not matches_remote_setting(fields.get("Content", ""), command["TblName"],
                                  command["TblItem"], command["NewValue"]):
        return None
    issued = recent_protocol_timestamp(command["DT"], sent)
    stamp = recent_protocol_timestamp(fields["DT"], received)
    if (issued is None or stamp is None or sent - issued > _SESSION_WINDOW
            or not 0 <= stamp - issued <= _SESSION_WINDOW):
        return None
    return stamp


def _consistent_attempt(existing: _Enrollment | None, plain: _PlainProof, wire: _Wire, layout: bool) -> bool:
    if existing is not None:
        return existing.include_tto == layout and wire.matches(existing.profile)
    return len(plain.attempts) < 256 and (not plain.attempts or layout == _setting_layout(plain.attempts[0]))


def _plain_table(wire: _Wire) -> bool:
    fields = wire.fields
    return (wire.order.count("ID_Device") == 1 and "Result" not in fields
            and fields.get("Reason") == "Table" and bool(fields.get("TblName"))
            and bool(fields.get("DT")) and _positive_counter(fields.get("ID_Set", "")) is not None)


def _load_record(device_id: str, record: object) -> _Enrollment:
    if not _DEVICE_ID.fullmatch(device_id) or not isinstance(record, dict):
        raise ValueError("invalid enrolled device")
    required = {"N", "K", "firmware", "include_tto"}
    if set(record) not in (required, required | {"plain"}) or type(record.get("plain", False)) is not bool:
        raise ValueError("invalid enrolled transport")
    n, k = record["N"], record["K"]
    firmware, include_tto = record["firmware"], record["include_tto"]
    if (type(n) is not int or type(k) is not int or type(include_tto) is not bool
            or (firmware is not None
                and (not isinstance(firmware, str) or not _FIRMWARE_ID.fullmatch(firmware)))):
        raise ValueError("invalid enrolled profile")
    return _Enrollment(VerProfile(n, k), firmware, include_tto, record.get("plain", False))


class VerProfiles:
    """Learn native BOX models and enroll acknowledged Cloud Setting layouts."""

    def __init__(
        self, *, clock: Callable[[], float] = time.time, state_path: Path | str | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self._clock = clock
        self._monotonic = monotonic or (time.monotonic if clock is time.time else clock)
        self._started = clock()
        self._state_path = Path(state_path) if state_path is not None else None
        self._proofs: dict[str, _DeviceProof] = {}
        self._flows: dict[str, _Flow] = {}
        self._enrollments, self._archive_registry_cold = self._load_enrollments()

    def _load_enrollments(self) -> tuple[dict[str, _Enrollment], bool]:
        path = self._state_path
        if path is None:
            return {}, True
        try:
            with path.open("rb") as stream:
                raw = stream.read(65_537)
            if len(raw) > 65_536:
                raise ValueError("profile state is too large")
            data = json.loads(raw, object_pairs_hook=_unique_json_object)
            if (not isinstance(data, dict) or set(data) != {"version", "enrollments"}
                    or type(data["version"]) is not int or data["version"] != 1):
                raise ValueError("unsupported profile state version")
            records = data.get("enrollments")
            if not isinstance(records, dict) or len(records) > _MAX_DEVICES:
                raise ValueError("invalid profile state registry")
            result = {}
            for device_id, record in records.items():
                result[device_id] = _load_record(device_id, record)
            return result, False
        except FileNotFoundError:
            return {}, True
        except (OSError, ValueError, RecursionError):
            _LOGGER.warning("Ignoring invalid retained wire profile state")
            return {}, False

    def _durable_enrollments(self) -> dict[str, _Enrollment]:
        # A restart must not silently erase unresolved live Cloud evidence.
        return {
            device: item for device, item in self._enrollments.items()
            if device not in self._proofs or not self._proofs[device].early_settings
        }

    def _save_enrollments(self, *, invalidate_on_failure: bool = True) -> bool:
        path = self._state_path
        if path is None:
            self._archive_registry_cold = False
            return True
        records = {device: item.record() for device, item in self._durable_enrollments().items()}
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, prefix=".ver-profile-", delete=False,
            ) as stream:
                temporary = Path(stream.name)
                json.dump({"version": 1, "enrollments": records}, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        except OSError:
            _LOGGER.warning("Could not save wire profile state")
            if invalidate_on_failure:
                # An empty or interrupted registry remains initialized on restart.
                # Removing it would make revoked archive evidence eligible again.
                try:
                    with path.open("w", encoding="utf-8") as tombstone:
                        json.dump({"version": 1, "enrollments": {}}, tombstone)
                        tombstone.flush()
                        os.fsync(tombstone.fileno())
                except OSError:
                    _LOGGER.warning("Could not invalidate previous wire profile state")
            return False
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    _LOGGER.debug("Could not remove temporary wire profile state")
        self._archive_registry_cold = False
        return True

    def _discard_enrollment(self, device_id: str) -> None:
        self._proofs[device_id].early_settings.clear()
        if self._enrollments.pop(device_id, None) is not None or self._archive_registry_cold:
            # Preserve the initialized registry, even when the last entry is removed.
            self._archive_registry_cold = False
            self._save_enrollments()

    def _withdraw_layout(self, device_id: str, proof: _DeviceProof) -> None:
        proof.ambiguous_layout = True
        self._discard_enrollment(device_id)
        self.status(device_id)

    def _retire(self, device_id: str, proof: _DeviceProof, reason: str) -> None:
        self._invalidate_proof_context(device_id, proof, reason)
        _LOGGER.info("Reset BOX wire evidence for %s reason=%s", device_id, reason)
        proof.ambiguous_layout = False
        proof.clock_epoch += 1
        proof.clock_readings.clear()
        proof.cloud_clock_readings.clear()
        proof.clock_step_back = False
        self._reset_native_proof(device_id, proof, reason)

    def _invalidate_proof_context(self, device_id: str, proof: _DeviceProof, reason: str) -> None:
        # A divergent BOX frame invalidates live proof, not an acknowledged
        # layout. A firmware or Cloud contradiction revokes both.
        if reason in {"profile_changed", "unsupported_profile"} and device_id in self._enrollments:
            # DT has one-second precision. Never qualify from an outage backlog.
            proof.cutoff = max(proof.cutoff, int(self._clock()))
        else:
            self._discard_enrollment(device_id)

    def _recover_layout(self, device_id: str, proof: _DeviceProof, now: float) -> None:
        """Bind a previously acknowledged Setting layout to a newly qualified BOX model."""
        existing = self._enrollments.get(device_id)
        candidate = proof.candidate
        if (existing is None or candidate is None or candidate == existing.profile
                or proof.ambiguous_layout or self._native_reason(proof, now) != "ready"):
            return
        # A known firmware must be corroborated after a rotation. An isolated
        # poll, an old report or a different device cannot supply this proof.
        if existing.firmware is not None:
            firmware = proof.firmware
            if (firmware is None or not self._fresh(firmware, now) or not firmware.matches(candidate)
                    or self._firmware_value(firmware) != existing.firmware):
                return
        if not all(sample.matches(candidate) for sample in proof.samples if self._fresh(sample, now)):
            return
        if self._commit_rotation(device_id, existing, candidate):
            _LOGGER.info("Requalified previously confirmed Setting layout from fresh BOX evidence for %s", device_id)

    def _commit_rotation(self, device_id: str, existing: _Enrollment, candidate: VerProfile) -> bool:
        pending = self._proofs[device_id].early_settings
        validated = tuple(pending)
        pending.clear()
        self._enrollments[device_id] = replace(existing, profile=candidate)
        if not self._save_enrollments(invalidate_on_failure=False):
            pending.extend(validated)
            self._enrollments[device_id] = existing
            return False
        return True

    def _reset_native_proof(self, device_id: str, proof: _DeviceProof, reason: str) -> None:
        proof.epoch += 1
        proof.candidate = None
        proof.basis = frozenset()
        proof.firmware = None
        proof.samples.clear()
        proof.early_polls.clear()
        proof.cutoff = max(proof.cutoff, proof.latest_box)
        proof.ready = proof.ever_ready = False
        self._reset_transport(proof)
        proof.block = reason
        for flow in self._flows.values():
            if flow.device_id == device_id:
                flow.pending = flow.firmware_poll = flow.last_dated = None
                flow.last_native = flow.clock_poll = None
                flow.plain_poll = None
                flow.awaiting_event = None

    @staticmethod
    def _reset_transport(proof: _DeviceProof) -> None:
        if proof.plain is not None:
            proof.plain = _PlainProof()

    def box_clock_offset(self, device_id: str) -> float:
        """Return the learned positive BOX clock shift, or zero without evidence."""
        proof = self._proofs.get(device_id)
        if proof is None:
            return 0.0
        self._check_wall_clock(device_id, proof, self._clock())
        return proof.clock_offset

    def box_clock_epoch(self, device_id: str) -> int:
        """Return the device-clock and wire-proof revision for readback correlation."""
        proof = self._proofs.get(device_id)
        if proof is None:
            return 0
        self._check_wall_clock(device_id, proof, self._clock())
        return proof.clock_epoch

    def box_timestamp(self, device_id: str, value: str) -> float | None:
        """Resolve BOX DT/Rdt with the current clock shift without learning from it."""
        shift = self.box_clock_offset(device_id)
        source = self._box_source_timestamp(value, self._clock(), shift)
        return source - shift if source is not None else None

    def box_readback_timestamp(self, device_id: str, value: str) -> float | None:
        """Resolve only native data from the running process and current proof epoch."""
        stamp = self.box_timestamp(device_id, value)
        proof = self._proofs.get(device_id)
        if stamp is None or stamp <= self._started:
            return None
        if proof is not None and (stamp < proof.cutoff
                                  or stamp + proof.clock_offset <= proof.readback_source_floor):
            return None
        return stamp

    @staticmethod
    def _box_source_timestamp(value: str, now: float, shift: float) -> float | None:
        return _unique_stamp(_protocol_stamps(value), now + shift - _MAX_AGE, now + shift + 2)

    def _observe_clock(self, device_id: str, proof: _DeviceProof, wire: _Wire, now: float) -> None:
        fields = wire.fields
        if (now <= self._started or fields.get("TblName") != "tbl_actual" or fields.get("ID_SubD", "0") != "0"
                or (proof.candidate is not None and not wire.matches(proof.candidate))):
            return
        source = _unique_stamp(_protocol_stamps(fields.get("DT", "")), now - 2, now + _MAX_CLOCK_ADVANCE)
        sequence = _positive_counter(fields.get("ID_Set", ""))
        if source is None or sequence is None:
            return
        readings = proof.clock_readings
        sample = _ClockReading(now, source, sequence)
        if readings and now - readings[-1].received > _MAX_AGE:
            readings.clear()
            proof.clock_step_back = False
        if readings:
            previous = readings[-1]
            if now <= previous.received or sequence <= previous.counter:
                return
            if source <= previous.source:
                # Recognize a clock step back only on a newer native sequence.
                if sample.advance >= proof.clock_offset - 2:
                    return
                readings.clear()
                proof.clock_step_back = True
        if sample.advance >= proof.clock_offset - 2:
            proof.clock_step_back = False
        readings.append(sample)
        if len(readings) < 3:
            return
        duration = now - readings[0].received
        advances = [reading.advance for reading in readings]
        low, high = min(advances), max(advances)
        earliest, latest = _CLOCK_SAMPLE_SPAN
        if not earliest <= duration <= latest or high - low > _CLOCK_SAMPLE_SPREAD:
            return
        offset = high if low > 2 else 0.0 if high <= 2 else proof.clock_offset
        if (abs(offset - proof.clock_offset) <= 2
                or (offset < proof.clock_offset and not proof.clock_step_back)):
            return
        self._change_clock(device_id, proof, offset, now, wall_bias=proof.cloud_wall_bias if offset else None)

    def _change_clock(
        self, device_id: str, proof: _DeviceProof, offset: float, now: float, *, wall_bias: float | None = None,
    ) -> None:
        if offset < proof.clock_offset:
            # Old and current raw dates overlap until the BOX clock passes its old high-water mark.
            proof.readback_source_floor = max(proof.readback_source_floor, proof.latest_box + proof.clock_offset)
        proof.clock_offset = offset
        proof.clock_epoch += 1
        proof.clock_step_back = False
        proof.cloud_clock_readings.clear()
        proof.cloud_wall_bias = wall_bias
        self._reset_native_proof(device_id, proof, "box_clock_changed")
        # Earlier observations were never qualified in this revised clock domain.
        proof.cutoff = max(proof.cutoff, now)

    def _check_wall_clock(self, device_id: str, proof: _DeviceProof, now: float) -> None:
        """Invalidate clock samples from before a proxy wall clock correction."""
        readings = proof.cloud_clock_readings
        bias = proof.cloud_wall_bias if proof.cloud_wall_bias is not None else (
            readings[-1].wall_bias if readings else None
        )
        if bias is None or abs(now - self._monotonic() - bias) <= _CLOCK_SAMPLE_SPREAD:
            return
        readings.clear()
        if proof.cloud_wall_bias is not None:
            proof.clock_readings.clear()
            self._change_clock(device_id, proof, 0.0, now)

    def _observe_cloud_assisted_clock(self, device_id: str, proof: _DeviceProof, wire: _Wire, now: float) -> None:
        readings = proof.cloud_clock_readings
        if (proof.clock_offset or proof.ready or len(readings) < 2 or wire.fields.get("ID_SubD", "0") != "0"
                or _positive_counter(wire.fields.get("ID_Set", "")) is None):
            return
        first, second = readings
        offset = ceil(max(first.advance, second.advance))
        if not second.received <= now <= first.received + _MAX_AGE:
            return
        source = _unique_stamp(
            _protocol_stamps(wire.fields.get("DT", "")),
            now + max(3, offset - _CLOUD_CLOCK_DIFFERENCE), now + min(offset + 2, _MAX_CLOCK_ADVANCE),
        )
        if source is None or wire.state is None or wire.ver is None or (wire.state, wire.ver, source) in proof.seen:
            return
        stamp = source - offset
        if stamp <= self._started or stamp < proof.cutoff:
            return
        # The Cloud clocks provide a time reference only. Match their two
        # native polls to this independently dated BOX frame before using it.
        profile = proof.candidate
        if profile is None:
            profile, _ = _identify([first.poll, second.poll, _Sample(wire, now, None)])
        if profile is None or not all(item.matches(profile) for item in (first.poll, second.poll, wire)):
            return
        proof.clock_readings.clear()
        self._change_clock(device_id, proof, offset, now, wall_bias=second.wall_bias)

    @staticmethod
    def _fresh(sample: _Sample, now: float) -> bool:
        return -2 <= now - sample.at <= _MAX_AGE

    def _native_reason(self, proof: _DeviceProof, now: float) -> str:
        if proof.plain is not None:
            return self._plain_reason(proof, proof.plain, now)
        return self._versioned_reason(proof, now)

    @staticmethod
    def _plain_reason(proof: _DeviceProof, plain: _PlainProof, now: float) -> str:
        if plain.fresh(proof.samples, now):
            return "ready"
        return "box_evidence_stale" if proof.ever_ready else proof.block

    def _versioned_reason(self, proof: _DeviceProof, now: float) -> str:
        profile = proof.candidate
        if profile is None:
            return proof.block
        fresh = {sample.wire.state for sample in proof.samples if self._fresh(sample, now)}
        if len(fresh) < 6 or len(fresh - proof.basis) < 3:
            return "box_evidence_stale" if proof.ever_ready else "box_profile_unconfirmed"
        return "ready"

    @staticmethod
    def _firmware_value(sample: _Sample | None) -> str | None:
        if sample is None:
            return None
        return sample.wire.fields.get("Fw") or sample.wire.fields.get("SW")

    def status(self, device_id: str) -> ProfileStatus:
        """Return a fresh enrollment for this device and its qualified layout."""
        proof = self._proofs.get(device_id)
        if proof is None:
            return ProfileStatus(None, "waiting_for_box", 0)
        now = self._clock()
        self._check_wall_clock(device_id, proof, now)
        reason = self._native_reason(proof, now)
        enrollment = self._enrollments.get(device_id)
        if proof.ambiguous_layout:
            reason = "ambiguous_setting_layout"
        elif reason == "ready" and not self._qualified(proof, enrollment):
            reason = "cloud_evidence_pending"
        if proof.ready and reason != "ready":
            proof.epoch += 1
        proof.ready = reason == "ready"
        proof.ever_ready |= proof.ready
        if proof.ready and enrollment is not None:
            return ProfileStatus(enrollment.profile, reason, proof.epoch, enrollment.include_tto, enrollment.plain)
        return ProfileStatus(None, reason, proof.epoch)

    @staticmethod
    def _qualified(proof: _DeviceProof, enrollment: _Enrollment | None) -> bool:
        if enrollment is None or enrollment.plain != (proof.plain is not None):
            return False
        return enrollment.plain or enrollment.profile == proof.candidate

    def archive_basis(self, device_id: str) -> tuple[VerProfile | None, int] | None:
        """A missing inbound profile is eligible only for a proven plain transport."""
        proof = self._proofs.get(device_id)
        if proof is None or proof.ambiguous_layout or proof.live_cloud_seen:
            return None
        self._check_wall_clock(device_id, proof, self._clock())
        if self._native_reason(proof, self._clock()) != "ready":
            return None
        existing = self._enrollments.get(device_id)
        if existing is None and not self._archive_registry_cold:
            return None
        if existing is not None and not self._qualified(proof, existing):
            return None
        return proof.candidate, proof.epoch

    def _compatible_basis(self, device_id: str, profile: VerProfile, epoch: int, layout: bool) -> bool:
        basis = self.archive_basis(device_id)
        if basis is None or basis[1] != epoch:
            return False
        if basis[0] is not None:
            return basis[0] == profile
        plain = self._proofs[device_id].plain
        existing = self._enrollments.get(device_id)
        return (plain is not None and plain.accepts(profile, layout)
                and (existing is None or existing.profile == profile))

    def can_adopt_archive_profile(
        self, device_id: str, profile: VerProfile, epoch: int, include_tto: bool, *,
        firmware: str | None = None,
    ) -> bool:
        """Check historical proof against current evidence without mutating state."""
        if not self._compatible_basis(device_id, profile, epoch, include_tto):
            return False
        existing = self._enrollments.get(device_id)
        live_firmware = self._firmware_value(self._proofs[device_id].firmware) or (
            existing.firmware if existing is not None else None
        )
        if firmware is not None and live_firmware is not None and live_firmware != firmware:
            return False
        if existing is None:
            return len(self._enrollments) < _MAX_DEVICES
        return existing.include_tto is include_tto

    def adopt_archive_profile(
        self, device_id: str, profile: VerProfile, epoch: int, include_tto: bool, *,
        firmware: str | None = None,
    ) -> bool:
        """Restore an accepted historical layout after its counters are retained."""
        if not self.can_adopt_archive_profile(device_id, profile, epoch, include_tto, firmware=firmware):
            return False
        if device_id not in self._enrollments:
            known_firmware = self._firmware_value(self._proofs[device_id].firmware) or firmware
            self._enrollments[device_id] = _Enrollment(
                profile, known_firmware, include_tto, self._proofs[device_id].plain is not None,
            )
            if not self._save_enrollments(invalidate_on_failure=False):
                del self._enrollments[device_id]
                return False
        return True

    def counter_storage_failed(self, device_id: str) -> None:
        """Invalidate prior and pending confirmations after losing a Cloud counter."""
        proof = self._proofs.get(device_id)
        if proof is not None:
            self._retire(device_id, proof, "counter_storage_failed")

    def _cancel_timer_candidate(self, device_id: str) -> None:
        """A new local command competes with any undated receipt on another socket."""
        proof = self._proofs.get(device_id)
        if proof is not None and proof.plain is not None:
            proof.plain.timer_candidate = None

    def note_local_send(self, session_id: str | None) -> None:
        """Prevent a locally generated Setting from proving a Cloud layout."""
        if session_id is not None and (flow := self._flows.get(session_id)) is not None:
            self._cancel_timer_candidate(flow.device_id)
            flow.occupied = True
            flow.plain_poll = None
            flow.awaiting_event = None
            flow.pending = None
            flow.clock_poll = None

    def note_forwarded_clock_poll(self, raw: bytes | None, session_id: str | None) -> None:
        """Arm one clock response for an actual, unambiguous upstream native poll."""
        flow = self._flows.get(session_id) if session_id is not None else None
        if flow is None:
            return
        flow.clock_poll = None
        sample = flow.last_native
        if (raw is None or flow.occupied or flow.quarantined or flow.clock_poll_used or sample is None
                or sample.wire.fields.get("Result") != "IsNewSet"):
            return
        now = self._clock()
        if (now <= self._started or not 0 <= now - sample.at <= _CLOUD_CLOCK_ROUNDTRIP
                or _parse(raw, allow_repeated_identity=False) != sample.wire):
            return
        flow.clock_poll_used = True
        flow.clock_poll = (_Sample(sample.wire, now, session_id), now - self._monotonic())

    def close_session(self, session_id: str | None) -> None:
        if session_id is not None:
            self._flows.pop(session_id, None)

    def _bind(self, session_id: str | None, device_id: str) -> _Flow | None:
        if session_id is None:
            return None
        flow = self._flows.get(session_id)
        if flow is None:
            flow = self._flows[session_id] = _Flow(device_id)
        elif flow.device_id != device_id:
            flow.quarantined = True
            flow.pending = None
            flow.clock_poll = None
        return flow

    def _learn(self, device_id: str, proof: _DeviceProof, now: float) -> None:
        if proof.candidate is not None:
            return
        distinct: dict[int, _Sample] = {}
        for sample in proof.samples:
            if sample.wire.state is not None and self._fresh(sample, now):
                distinct.setdefault(sample.wire.state, sample)
        if len(distinct) < 3:
            return
        basis_states = list(distinct)[-3:]
        basis = [distinct[state] for state in basis_states]
        model, inconsistent = _identify(basis)
        if inconsistent:
            # Keep the last observation as the beginning of a possible new epoch.
            latest = basis[-1]
            self._retire(device_id, proof, "unsupported_profile")
            if latest.at >= proof.cutoff:
                proof.samples.append(latest)
            return
        if model is not None and self._consistent_recovery(device_id, proof, model, now):
            proof.candidate = model
            proof.basis = frozenset(basis_states)

    def _consistent_recovery(self, device_id: str, proof: _DeviceProof, model: VerProfile, now: float) -> bool:
        """Check evidence received before enough dated samples existed to select a model."""
        if any(not item.matches(model) for item in proof.early_settings):
            self._retire(device_id, proof, "cloud_profile_changed")
            return False
        if any(not item.matches(model) for item in proof.early_polls if self._fresh(item, now)):
            self._retire(device_id, proof, "profile_changed")
            return False
        proof.early_polls.clear()
        if proof.early_settings and self._enrollments[device_id].profile == model:
            proof.early_settings.clear()
            self._save_enrollments()
        return True

    def _observe_firmware(
        self, device_id: str, proof: _DeviceProof, sample: _Sample, flow: _Flow | None,
    ) -> None:
        if proof.firmware is not None and sample.at < proof.firmware.at:
            return
        value = self._firmware_value(sample)
        if not value or not _FIRMWARE_ID.fullmatch(value):
            return
        enrollment = self._enrollments.get(device_id)
        prior = self._firmware_value(proof.firmware) or (enrollment.firmware if enrollment else None)
        if prior and prior != value:
            self._retire(device_id, proof, "firmware_changed")
        if sample.wire.fields.get("Result") == "IsNewFW":
            if flow is not None:
                flow.firmware_poll = sample
                self._bind_firmware_poll(device_id, proof, flow)
        else:
            self._remember_firmware(device_id, proof, sample)

    def _remember_firmware(self, device_id: str, proof: _DeviceProof, sample: _Sample) -> None:
        if proof.firmware is not None and sample.at < proof.firmware.at:
            return
        proof.firmware = sample
        enrollment = self._enrollments.get(device_id)
        if enrollment is not None and enrollment.firmware is None:
            self._enrollments[device_id] = replace(enrollment, firmware=self._firmware_value(sample))
            self._save_enrollments()

    def _bind_firmware_poll(self, device_id: str, proof: _DeviceProof, flow: _Flow) -> None:
        poll, dated = flow.firmware_poll, flow.last_dated
        if poll is not None and dated is not None and abs(poll.at - dated.at) <= _SESSION_WINDOW:
            bound = _Sample(poll.wire, min(poll.at, dated.at), poll.session)
            self._remember_firmware(device_id, proof, bound)

    def _observe_poll(self, device_id: str, proof: _DeviceProof, sample: _Sample, flow: _Flow | None) -> None:
        if proof.candidate is not None and not sample.matches(proof.candidate):
            self._retire(device_id, proof, "profile_changed")
        if proof.candidate is None and proof.samples and device_id in self._enrollments:
            proof.early_polls.append(sample)
        if flow is not None:
            flow.last_native = sample
        if sample.wire.fields["Result"] == "IsNewFW":
            self._observe_firmware(device_id, proof, sample, flow)
            self._recover_layout(device_id, proof, sample.at)

    def _versioned_proof(self, device_id: str) -> _DeviceProof | None:
        if device_id not in self._proofs and len(self._proofs) >= _MAX_DEVICES:
            return None
        if device_id not in self._proofs:
            self._proofs[device_id] = _DeviceProof()
        proof = self._proofs[device_id]
        enrolled = self._enrollments.get(device_id)
        if proof.plain is not None or (enrolled is not None and enrolled.plain):
            proof.plain = None
            self._retire(device_id, proof, "profile_changed_transport")
        return proof

    def _plain_box(self, device_id: str, wire: _Wire, session: str | None, now: float) -> int | None:
        fields = wire.fields
        poll = is_plain_poll(wire, device_id)
        if not poll and not _plain_table(wire):
            return None
        existing = self._enrollments.get(device_id)
        if existing is not None and not existing.plain:
            return None
        if device_id not in self._proofs and len(self._proofs) < _MAX_DEVICES:
            self._proofs[device_id] = _DeviceProof(plain=_PlainProof())
        proof = self._proofs.get(device_id)
        if proof is None or proof.plain is None:
            return None
        flow = self._bind(session, device_id)
        if flow is None or flow.quarantined:
            return None
        self.status(device_id)
        if poll:
            flow.pending = None
            flow.awaiting_event = None
            flow.plain_poll = proof.plain.latest_poll = now
            if fields.get("Result") == "IsNewFW":
                self._observe_firmware(device_id, proof, _Sample(wire, now, session), flow)
            return None
        return self._plain_table_sample(device_id, proof, flow, _Sample(wire, now, session))

    def _fresh_plain_stamp(self, proof: _DeviceProof, sample: _Sample) -> float | None:
        fields = sample.wire.fields
        stamp = recent_protocol_timestamp(fields["DT"], sample.at)
        if stamp is None or stamp <= self._started or stamp < proof.cutoff:
            return None
        signature = (int(fields["ID_Set"]), int(fields["CRC"]), stamp)
        if signature in proof.seen:
            return None
        if len(proof.seen) >= 4096:
            proof.seen = {key: at for key, at in proof.seen.items() if sample.at - at <= _MAX_AGE}
        if len(proof.seen) >= 4096:
            return None
        proof.seen[signature] = sample.at
        return stamp

    def _plain_table_sample(
        self, device_id: str, proof: _DeviceProof, flow: _Flow, sample: _Sample,
    ) -> int | None:
        fields = sample.wire.fields
        stamp = self._fresh_plain_stamp(proof, sample)
        if stamp is None:
            if fields.get("TblName") == "tbl_events" and fields.get("Type") == "Setting":
                flow.awaiting_event = None
            return None
        flow.last_dated = replace(sample, at=min(stamp, sample.at))
        if fields["TblName"] == "tbl_box_prms" and fields.get("SW"):
            self._observe_firmware(device_id, proof, flow.last_dated, flow)
        else:
            self._bind_firmware_poll(device_id, proof, flow)
        if flow.last_dated is None:
            return None
        proof.latest_box = max(proof.latest_box, stamp)
        proof.samples.append(flow.last_dated)
        proof.block = "box_profile_unconfirmed"
        self._observe_plain_event(proof, flow, sample)
        return int(fields["ID_Set"]) if self.status(device_id).profile is not None else None

    def _observe_plain_event(self, proof: _DeviceProof, flow: _Flow, sample: _Sample) -> None:
        pending = flow.awaiting_event
        if pending is None or proof.plain is None:
            return
        if pending is not proof.plain.timer_candidate or sample.at - pending.received > _SESSION_WINDOW:
            flow.awaiting_event = None
            return
        fields = sample.wire.fields
        if fields.get("TblName") != "tbl_events" or fields.get("Type") != "Setting":
            return
        flow.awaiting_event = None
        stamp = setting_event_stamp(pending.sample.wire, sample.wire, pending.received, sample.at)
        if (stamp is not None and not proof.ambiguous_layout and proof.epoch == pending.epoch
                and self._native_reason(proof, sample.at) == "ready"):
            self._confirm_plain(flow, proof, pending, proof.plain, stamp)

    def observe_box(self, raw: bytes, session_id: str | None) -> int | None:
        """Consume native BOX evidence and expose a qualified counter if present."""
        wire = _parse(raw, allow_repeated_identity=True)
        if wire is None:
            return None
        now = self._clock()
        fields = wire.fields
        result = fields.get("Result")
        if result in {"ACK", "NACK"}:
            self._observe_reply(wire, session_id, now)
            return None
        device_id = fields.get("ID_Device", "")
        if not _DEVICE_ID.fullmatch(device_id):
            return None
        if wire.ver is None:
            return self._plain_box(device_id, wire, session_id, now)
        flow = self._bind(session_id, device_id)
        if flow is not None and flow.quarantined:
            return None
        proof = self._versioned_proof(device_id)
        if proof is None or wire.state is None:
            return None
        self.status(device_id)
        if result in BOX_POLL_RESULTS:
            self._observe_poll(device_id, proof, _Sample(wire, now, session_id), flow)
            return None

        if not fields.get("TblName") or fields.get("Reason") != "Table":
            return None
        if flow is not None:
            self._observe_clock(device_id, proof, wire, now)
            self._observe_cloud_assisted_clock(device_id, proof, wire, now)
        source_stamp = self._box_source_timestamp(fields.get("DT", ""), now, proof.clock_offset)
        if source_stamp is None:
            return None
        stamp = source_stamp - proof.clock_offset
        if stamp <= self._started or stamp < proof.cutoff:
            return None
        signature = (wire.state, wire.ver, source_stamp)
        if len(proof.seen) >= 4096:
            proof.seen = {key: at for key, at in proof.seen.items() if now - at <= _MAX_AGE}
        if signature in proof.seen or len(proof.seen) >= 4096:
            return None
        proof.seen[signature] = now
        if proof.candidate is not None and not wire.matches(proof.candidate):
            self._retire(device_id, proof, "profile_changed")
            if stamp < proof.cutoff:
                return None
        sample = _Sample(wire, min(now, stamp), session_id)
        if fields.get("TblName") == "tbl_box_prms" and fields.get("SW"):
            self._observe_firmware(device_id, proof, sample, flow)
        if stamp < proof.cutoff:
            return None
        proof.latest_box = max(proof.latest_box, stamp)
        proof.samples.append(sample)
        proof.block = "box_profile_unconfirmed"
        if flow is not None:
            flow.last_native = _Sample(wire, now, session_id)
            flow.last_dated = sample
            if not fields.get("SW"):
                self._bind_firmware_poll(device_id, proof, flow)
        self._learn(device_id, proof, now)
        self._recover_layout(device_id, proof, now)
        if self.status(device_id).profile is not None:
            return _positive_counter(fields.get("ID_Set", ""))
        return None

    @staticmethod
    def _update_event_wait(flow: _Flow, wire: _Wire | None) -> None:
        # END closes a Cloud transaction. BOX event tables may arrive later on this socket.
        if (wire is None or wire.fields.get("Reason") == "Setting"
                or wire.fields.get("Result") not in {"END", "ACK"}):
            flow.awaiting_event = None

    def _plain_cloud(self, raw: bytes, flow: _Flow, proof: _DeviceProof, plain: _PlainProof) -> None:
        """One observed poll can establish at most one live Cloud exchange."""
        poll, flow.plain_poll = flow.plain_poll, None
        flow.pending = None
        wire = _parse(raw, allow_repeated_identity=False)
        self._update_event_wait(flow, wire)
        if wire is None:
            if b"<Reason>Setting" in raw:
                self._withdraw_layout(flow.device_id, proof)
            return
        fields = wire.fields
        if fields.get("Reason") != "Setting":
            return
        plain.timer_candidate = None
        device = flow.device_id
        existing = self._enrollments.get(device)
        layout = _setting_layout(wire)
        if (fields.get("ID_Device") != device or layout is None or setting_counters(fields) is None
                or not _consistent_attempt(existing, plain, wire, layout)):
            self._withdraw_layout(device, proof)
            return
        if existing is not None:
            return
        plain.attempts.append(wire)
        now = self._clock()
        stamp = recent_protocol_timestamp(fields["TSec"], now, utc=True)
        if (poll is not None and 0 <= now - poll <= _SESSION_WINDOW
                and stamp is not None and now - stamp <= _SESSION_WINDOW):
            flow.pending = _Pending(_Sample(wire, stamp, None), now, proof.epoch, layout)
            plain.timer_candidate = flow.pending

    def _confirm_plain(
        self, flow: _Flow, proof: _DeviceProof, pending: _Pending, plain: _PlainProof, stamp: float,
    ) -> None:
        if flow.device_id in self._enrollments:
            return
        # A generic ACK may fall inside the clock tolerance of two exchanges.
        plain.confirmed.setdefault(stamp, pending.sample)
        profile, conflict = confirmed_profile(list(plain.confirmed.values()), plain.attempts)
        if conflict:
            self._withdraw_layout(flow.device_id, proof)
        elif profile is not None and len(self._enrollments) < _MAX_DEVICES:
            self._enrollments[flow.device_id] = _Enrollment(
                profile, self._firmware_value(proof.firmware), pending.include_tto, plain=True,
            )
            if not self._save_enrollments(invalidate_on_failure=False):
                del self._enrollments[flow.device_id]

    def observe_cloud(self, raw: bytes, session_id: str | None) -> None:
        """Track an exact natural Setting or clock response on its actual BOX flow."""
        flow = self._flows.get(session_id) if session_id is not None else None
        if flow is None or flow.quarantined:
            return
        proof = self._proofs.get(flow.device_id)
        if proof is not None and proof.plain is not None:
            self._plain_cloud(raw, flow, proof, proof.plain)
            return
        self._versioned_cloud(raw, flow, session_id)

    def _versioned_cloud(self, raw: bytes, flow: _Flow, session_id: str | None) -> None:
        clock_poll, flow.clock_poll = flow.clock_poll, None
        has_reason_tag = b"<Reason" in raw
        if not has_reason_tag and b"<Result" not in raw:
            return
        wire = _parse(raw, allow_repeated_identity=False)
        if wire is None:
            if has_reason_tag or b"<Result>NACK</Result>" in raw:
                flow.occupied = True
                flow.pending = None
            return
        fields = wire.fields
        if wire.order == _CLOUD_CLOCK_ORDER and fields.get("Result") == "END" and clock_poll is not None:
            self._observe_cloud_clock(flow, wire, clock_poll)
            return
        if fields.get("Result") == "NACK":
            flow.occupied = True
            flow.pending = None
            return
        if fields.get("Reason") != "Setting":
            return
        self._versioned_setting(flow, wire, session_id)

    def _versioned_setting(self, flow: _Flow, wire: _Wire, session_id: str | None) -> None:
        fields = wire.fields
        occupied = flow.occupied
        flow.occupied = True
        flow.pending = None
        device_id = flow.device_id
        proof = self._proofs.get(device_id)
        if proof is None:
            return
        now = self._clock()
        self._check_wall_clock(device_id, proof, now)
        if (fields.get("ID_Device") != device_id or flow.last_native is None
                or now - flow.last_native.at > _SESSION_WINDOW):
            return
        # Live traffic owns enrollment for the rest of this boot, even without an ACK.
        proof.live_cloud_seen = True
        stamp = recent_protocol_timestamp(fields.get("TSec", ""), now, utc=True)
        include_tto = _setting_layout(wire)
        if stamp is not None and (stamp < proof.cutoff or now - stamp > _SESSION_WINDOW):
            return
        future_cloud_stamp = None
        if stamp is None:
            future_cloud_stamp = self._compatible_future_cloud_stamp(proof, fields, now)
            if future_cloud_stamp is None:
                return
            stamp = now
        setting = _Sample(wire, stamp, session_id)
        profile = self._check_cloud_model(device_id, proof, setting, include_tto, future_cloud_stamp)
        if profile is None:
            return
        if (occupied or include_tto is None
                or self._native_reason(proof, now) != "ready" or not flow.last_native.matches(profile)
                or wire.state in {sample.wire.state for sample in proof.samples}):
            return
        if future_cloud_stamp is not None:
            proof.future_cloud_highwater = future_cloud_stamp
        self.status(device_id)
        flow.pending = _Pending(setting, now, proof.epoch, include_tto, future_cloud_stamp)

    def _check_cloud_model(
        self, device_id: str, proof: _DeviceProof, setting: _Sample,
        include_tto: bool | None, future_cloud_stamp: float | None,
    ) -> VerProfile | None:
        existing = self._enrollments.get(device_id)
        if existing is not None and include_tto != existing.include_tto and future_cloud_stamp is None:
            self._withdraw_layout(device_id, proof)
            return None
        profile = proof.candidate
        if profile is None:
            if existing is not None and future_cloud_stamp is None:
                self._defer_setting(device_id, proof, setting)
            return None
        if not setting.matches(profile):
            if future_cloud_stamp is None:
                self._retire(device_id, proof, "cloud_profile_changed")
            return None
        return profile

    def _defer_setting(self, device_id: str, proof: _DeviceProof, setting: _Sample) -> None:
        """Keep unresolved Settings through BOX resets, never evict a possible contradiction."""
        if len(proof.early_settings) == proof.early_settings.maxlen:
            self._withdraw_layout(device_id, proof)
            return
        proof.early_settings.append(setting)
        if len(proof.early_settings) == 1:
            self._save_enrollments()

    def _observe_cloud_clock(self, flow: _Flow, wire: _Wire, clock_poll: tuple[_Sample, float]) -> None:
        proof = self._proofs.get(flow.device_id)
        if proof is None or flow.occupied:
            return
        now, monotonic = self._clock(), self._monotonic()
        self._check_wall_clock(flow.device_id, proof, now)
        poll, forwarded_bias = clock_poll
        bias = now - monotonic
        if (proof.clock_offset or proof.ready or abs(bias - forwarded_bias) > _CLOCK_SAMPLE_SPREAD
                or not 0 <= now - poll.at <= _CLOUD_CLOCK_ROUNDTRIP):
            return
        source = _unique_stamp(
            _protocol_stamps(wire.fields["Time"], naive_only=True)
            & _protocol_stamps(wire.fields["UTCTime"], utc=True, naive_only=True),
            now + 3, now + _MAX_CLOCK_ADVANCE,
        )
        state, ver = poll.wire.state, poll.wire.ver
        if source is None or state is None or ver is None:
            return
        # Keep duplicates out even if they are resent on different sockets.
        seen = proof.cloud_clock_polls
        signature = state, ver
        if monotonic - seen.get(signature, float("-inf")) <= _MAX_AGE:
            return
        if len(seen) >= 256:
            seen = proof.cloud_clock_polls = {item: at for item, at in seen.items() if monotonic - at <= _MAX_AGE}
        if len(seen) >= 256:
            return
        readings = proof.cloud_clock_readings
        sample = _CloudClockReading(poll, now, source, bias)
        if readings:
            previous = readings[-1]
            if (now <= previous.received or source <= previous.source or poll.session == previous.poll.session):
                return
            if (now - previous.received > _MAX_AGE
                    or abs(sample.advance - previous.advance) > _CLOCK_SAMPLE_SPREAD):
                readings.clear()
            elif now - previous.received < _CLOCK_SAMPLE_SPAN[0]:
                return
        readings.append(sample)
        seen[signature] = monotonic

    @staticmethod
    def _compatible_future_cloud_stamp(proof: _DeviceProof, fields: dict[str, str], now: float) -> float | None:
        """Retain a future UTC candidate only for same-flow corroboration by the BOX."""
        if not proof.clock_offset or not -2 <= now - proof.latest_box <= _MAX_AGE or now < proof.cutoff:
            return None
        stamp = _future_cloud_timestamp(fields.get("TSec", ""), now, proof.clock_offset)
        if stamp is None or stamp <= proof.future_cloud_highwater:
            return None
        return stamp

    def _observe_reply(self, wire: _Wire, session_id: str | None, now: float) -> None:
        flow = self._flows.get(session_id) if session_id is not None else None
        if flow is None or flow.quarantined:
            return
        flow.awaiting_event = None
        if flow.pending is not None:
            self._match_pending_reply(flow, flow.pending, wire, now)

    def _match_pending_reply(self, flow: _Flow, pending: _Pending, wire: _Wire, now: float) -> None:
        fields = _receipt_fields(wire)
        if (fields is None or fields.get("Result") == "NACK"
                or fields.get("ID_Device", flow.device_id) != flow.device_id):
            flow.pending = None
            return
        if fields.get("Reason") != "Setting":
            return
        flow.pending = None
        proof = self._proofs[flow.device_id]
        if (proof.ambiguous_layout or pending.epoch != proof.epoch
                or not 0 <= now - pending.received <= _SESSION_WINDOW
                or self._native_reason(proof, now) != "ready"):
            return
        if proof.plain is not None and is_timer_ack(wire):
            flow.awaiting_event = pending
            return
        self._dated_reply(flow, proof, wire, pending, fields)

    def _dated_reply(
        self, flow: _Flow, proof: _DeviceProof, wire: _Wire, pending: _Pending, fields: dict[str, str],
    ) -> None:
        profile = proof.candidate
        stamp = self.box_timestamp(flow.device_id, fields.get("Rdt", ""))
        command = pending.sample.wire.fields
        if (stamp is None or stamp < pending.sample.at - 2
                or wire.ver is not None and (profile is None or not wire.matches(profile))
                or any(fields.get(tag, command[expected]) != command[expected]
                       for tag, expected in _SETTING_REPLY_ECHOES.items())):
            return
        self._accept_reply(flow, proof, pending, stamp)

    def _accept_reply(self, flow: _Flow, proof: _DeviceProof, pending: _Pending, stamp: float) -> None:
        profile = proof.candidate
        if proof.plain is not None:
            self._confirm_plain(flow, proof, pending, proof.plain, stamp)
            return
        if profile is None:
            return
        if pending.future_cloud_stamp is not None:
            raw_box_stamp = stamp + proof.clock_offset
            if not -2 <= raw_box_stamp - pending.future_cloud_stamp <= _SESSION_WINDOW:
                return
        self._confirm_layout(flow.device_id, proof, profile, pending.include_tto)

    def _confirm_layout(
        self, device_id: str, proof: _DeviceProof, profile: VerProfile, include_tto: bool,
    ) -> None:
        existing = self._enrollments.get(device_id)
        if existing is not None:
            if existing.include_tto != include_tto:
                self._withdraw_layout(device_id, proof)
            elif existing.profile != profile:
                self._commit_rotation(device_id, existing, profile)
        elif len(self._enrollments) < _MAX_DEVICES:
            self._enrollments[device_id] = _Enrollment(profile, self._firmware_value(proof.firmware), include_tto)
            self._save_enrollments()
