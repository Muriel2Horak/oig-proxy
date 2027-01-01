"""Deliver settings with device-scoped profile and wire correlation."""

from __future__ import annotations

import asyncio
from collections import OrderedDict, defaultdict, deque
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from copy import deepcopy
import json
import logging
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import time
import threading
from uuid import uuid4
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Callable

from protocol.archive_enrollment import ArchiveEnrollment, scan_archive_enrollment_with_clock
from protocol.frames import build_setting_frame, czech_local_datetime_from_epoch
from protocol.parser import matches_remote_setting, parse_mode_start, parse_parameter_change, same_setting_value
from protocol.ver_profile import (
    ProfileStatus, VerProfile, VerProfiles, is_timer_receipt, native_frame_fields, parse_setting_reply, qualified_poll,
)
from settings_constraints import AC_CHARGE_CONTROL, PowerControlLimits, is_setting_allowed, validate_setting_value
from telemetry.settings_audit import (
    TERMINAL_STEPS,
    SettingResult,
    SettingStep,
    is_stronger_ack,
    make_incoming_record,
    make_step_record,
)
from .state import TwinSetting

if TYPE_CHECKING:
    from mqtt.client import MQTTClient
    from telemetry.collector import TelemetryCollector
    from .state import TwinQueue


logger = logging.getLogger(__name__)


_MAX_MSG_ID = 2**31 - 1
_MAX_ID_SET = 9_999_999_999
_RECEIPT_CLOCK_SKEW = timedelta(seconds=2)
# Native Setting events have been observed about six seconds behind the local send.
_NATIVE_EVENT_CLOCK_LAG = timedelta(seconds=7)
_LOCAL_ACK_TIMEOUT_S = 30.0
_CLOUD_OBSERVATION_TIMEOUT_S = 60.0
_POLL_SKIP_LOG_INTERVAL_S = 30.0
_POLL_SKIP_LOG_KEYS = 128
_MODE_SETTING = ("tbl_box_prms", "MODE")
_READBACK_SETTING = ("tbl_box_prms", "SA")
_READBACK_TRIGGER = (*_READBACK_SETTING, 1)
_RESET_SETTING = ("tbl_box_prms", "RQRESET")
_TRIGGER_ONLY_SETTINGS = frozenset({_READBACK_SETTING, _RESET_SETTING})


@dataclass(frozen=True)
class _CounterState:
    msg_id: int | None = None
    id_set: int | None = None


@dataclass
class _CloudPendingSetting:
    setting: TwinSetting
    device_id: str
    tracked_at: float
    wire_dt: datetime | None = None
    reason_setting_seen: bool = False
    reason_setting_at: float | None = None
    session_id: str | None = None
    reply_ambiguous: bool = False
    event_ambiguous: bool = False


@dataclass(frozen=True)
class _SelectedRequest:
    """Freeze admitted scalar data while retaining the exact source request identity."""

    source: TwinSetting
    table: str
    key: str
    value: Any
    enqueued_at: float
    raw_text: str
    audit_id: str
    msg_id: int
    id_set: int
    confirm: str
    profile_epoch: int | None
    device_id: str
    retried: bool

    @classmethod
    def capture(cls, source: TwinSetting, value: Any) -> _SelectedRequest:
        """Copy admitted scalar fields independently from the replaceable queue DTO."""
        return cls(source, source.table, source.key, value, source.enqueued_at,
                   source.raw_text, source.audit_id, source.msg_id, source.id_set,
                   source.confirm, source.profile_epoch, source.device_id, source.retried)

    def as_setting(self) -> TwinSetting:
        """Expose an isolated compatibility DTO without leaking the private snapshot."""
        return TwinSetting(self.table, self.key, self.value, self.enqueued_at,
                           self.raw_text, self.audit_id, self.msg_id, self.id_set,
                           self.confirm, self.profile_epoch, self.device_id)


@dataclass(frozen=True)
class _BoxObservation:
    """Separate inbound BOX counter namespace from outbound transport IDs."""

    highwater: int
    epoch: int
    session_id: str | None
    source_dt: datetime
    received_at: float | None
    clock_epoch: int
    earlier_clock: tuple[datetime, float] | None = None
    latest_shared_source_dt: datetime | None = None

    @property
    def latest_source_dt(self) -> datetime:
        """Preserve the clock sample while ordering sources that share its counter."""
        return self.latest_shared_source_dt or self.source_dt


@dataclass(frozen=True)
class _EarlyModeTransition:
    stamp: datetime
    counter: int


@dataclass(frozen=True)
class _LocalInflight:
    request: _SelectedRequest
    device_id: str
    selected_at: float
    session_id: str | None
    profile_status: ProfileStatus
    wire_dt: datetime | None = None
    wire_counters: _CounterState | None = None
    wire_box: _BoxObservation | None = None
    box_clock_epoch: int = 0
    cloud_generation: int = 0
    cloud_revision: int = 0
    legacy_cloud_generation: int = 0
    injected_at: float | None = None
    injected_wall_dt: datetime | None = None
    reply_ambiguous: bool = False
    event_ambiguous: bool = False
    retain_receipt: bool = False
    online_poll: bytes | None = None
    early_mode_transition: _EarlyModeTransition | None = None
    requires_timer_pair: bool = False
    readback_only: bool = False
    repeated_sa: bool = False

    @property
    def requires_wire_echo(self) -> bool:
        return self.readback_only or self.repeated_sa


@dataclass(frozen=True)
class _OnlineReceipt:
    """Fence replies from the completed local command on this socket."""

    poll: bytes
    device_id: str
    profile_status: ProfileStatus
    stamp: datetime
    retry_audit_id: str | None = None
    replayed_targets: frozenset[tuple[str, str]] = frozenset()
    readback_only: bool = False
    timer_confirmed: bool = False
    timer_pending: bool = False


@dataclass(frozen=True)
class _TimerAck:
    """Keep the original immutable write after an anonymous ACK, never a queue entry."""

    context: _LocalInflight
    received_at: float


@dataclass(frozen=True)
class _PollSlot:
    """Bind poll ownership to the socket and its permitted readback use."""

    session_id: str | None
    previous: _OnlineReceipt | None
    readback_only: bool

    def repeats_receipt(self, online_poll: bytes) -> bool:
        return self.previous is not None and online_poll == self.previous.poll and not self.readback_only

    @property
    def follows_timer(self) -> bool:
        return self.previous is not None and self.previous.timer_confirmed

    def blocked_for_writes(self, quarantine: set[str | None]) -> bool:
        return not self.readback_only and (
            self.session_id in quarantine or self.previous is not None and self.previous.timer_pending
        )


@dataclass(frozen=True)
class _EventOwner:
    """One resolved event consumer shared by the local and cloud compatibility APIs."""

    source: str
    request: Any


class TwinDelivery:
    """Manages delivery of pending settings to BOX via proxy.

    Session-level tracking ensures only one setting is in-flight per TCP session.
    Cloud-initiated settings take priority over local queue.
    """

    def __init__(
        self,
        twin_queue: TwinQueue,
        mqtt: MQTTClient,
        inflight_timeout_s: float | None = None,
        telemetry_collector: TelemetryCollector | None = None,
        on_result: Callable[[dict[str, Any]], None] | None = None,
        on_profile_change: Callable[[], None] | None = None,
        *,
        profile_state_path: Path | None = None,
        counter_state_path: Path | None = None,
        archive_path: Path | None = None,
        box_writes_enabled: bool = True,
        power_limits: PowerControlLimits = PowerControlLimits(),
    ) -> None:
        self._twin_queue = twin_queue
        self._mqtt = mqtt
        self._inflight_timeout_s = _LOCAL_ACK_TIMEOUT_S if inflight_timeout_s is None else inflight_timeout_s
        self._cloud_observation_timeout_s = (
            _CLOUD_OBSERVATION_TIMEOUT_S if inflight_timeout_s is None else inflight_timeout_s
        )
        self._telemetry_collector = telemetry_collector
        self._box_writes_enabled = box_writes_enabled
        self._power_limits = power_limits

        # Cloud-initiated setting tracking
        self._cloud_pending: dict[tuple[str, str, str], deque[_CloudPendingSetting]] = defaultdict(deque)
        self._cloud_legacy_sessions: set[str | None] = set()

        # Session-level inflight tracking: session_id -> (table, key, since)
        self._session_inflight: dict[str, tuple[str, str, float]] = {}

        # Global inflight for backward compatibility
        self._inflight_key: tuple[str, str] | None = None
        self._inflight_device_id: str | None = None
        self._inflight_since: float | None = None
        self._local_inflight: _LocalInflight | None = None
        self._counter_state_path = counter_state_path
        self._counters = self._load_counters()
        self._unsaved_counters: dict[str, _CounterState] = {}

        self._recorded_terminal: dict[str, SettingStep] = {}
        self._on_result = on_result
        self._profiles = VerProfiles(state_path=profile_state_path)
        self._archive_path = archive_path
        self._archive_cutoff = time.time()
        self._archive_attempts: dict[str, tuple[VerProfile | None, int]] = {}
        self._archive_cloud_revision: dict[str, int] = defaultdict(int)
        self._last_profile_status: dict[str, ProfileStatus] = {}
        self._on_profile_change = on_profile_change
        self._result_lock = threading.Lock()
        self._terminal_results: set[str] = set()
        self._box_observations: dict[str, _BoxObservation] = {}
        self._consumed_box_counters: dict[str, int] = {}
        self._consumed_event_bases: set[tuple[str, ...]] = set()
        self._consumed_unqualified_events: set[tuple[str, ...]] = set()
        self._consumed_event_counters: set[tuple[str, ...]] = set()
        self._generic_reply_quarantine: set[str | None] = set()
        self._used_local_sessions: set[str] = set()
        self._online_sa_sessions: set[str] = set()
        self._online_receipts: dict[str, _OnlineReceipt] = {}
        self._timer_acks: dict[str, _TimerAck] = {}
        self._terminal_local_timeouts: dict[str, _SelectedRequest] = {}
        self._retry_pending: dict[str, _LocalInflight] = {}
        self._event_receipts: dict[str, _LocalInflight] = {}
        self._cloud_generations: dict[tuple[str, str, str], int] = defaultdict(int)
        self._legacy_cloud_generation = 0
        self._poll_skip_logs: OrderedDict[tuple[str, str, str], tuple[str, float]] = OrderedDict()
        register_drop = getattr(self._twin_queue, "set_drop_callback", None)
        if callable(register_drop):
            register_drop(self._queue_dropped)

    def profile_status(self, device_id: str) -> ProfileStatus:
        """Return the current proof used by the actual wire gate."""
        return self._profiles.status(device_id)

    async def restore_archived_control(self, device_id: str) -> bool:
        """Recover a historical layout and counters against current native evidence."""
        path = self._archive_path
        if path is None or not self._box_writes_enabled:
            return False
        counters = self._counters.get(device_id, _CounterState())
        if counters.msg_id is not None and self.profile_status(device_id).profile is not None:
            return False
        basis = self._profiles.archive_basis(device_id)
        if basis is None or self._archive_attempts.get(device_id) == basis:
            return False
        self._archive_attempts[device_id] = basis
        model, _ = basis
        box_clock_offset = self._profiles.box_clock_offset(device_id)
        revision = self._archive_cloud_revision[device_id]
        historical = await asyncio.to_thread(
            scan_archive_enrollment_with_clock, path, device_id, model, cutoff=self._archive_cutoff,
            box_clock_offset=box_clock_offset,
        )
        if historical is None or self._archive_cloud_revision[device_id] != revision:
            return False
        return self._adopt_archive(device_id, basis, historical)

    def _adopt_archive(
        self, device_id: str, basis: tuple[VerProfile | None, int], historical: ArchiveEnrollment,
    ) -> bool:
        model, epoch = basis
        model = model or historical.profile
        if model is None:
            return False
        layout = (device_id, model, epoch, historical.include_tto)
        if not self._profiles.can_adopt_archive_profile(*layout, firmware=historical.firmware):
            return False
        try:
            self._observe_counters(device_id, historical.msg_id, historical.id_set)
        except ValueError:
            logger.warning("Could not preserve archived Setting counters for %s", device_id, exc_info=True)
            return False
        if not self._profiles.adopt_archive_profile(*layout, firmware=historical.firmware):
            return False
        self._refresh_profile_status(device_id)
        logger.info("Restored control layout and counters from a confirmed Cloud Setting for %s", device_id)
        return True

    def box_readback_time(self, device_id: str, source_dt: str) -> tuple[int, float | None]:
        """Share the qualified BOX clock with parameter synchronization."""
        return self._profiles.box_clock_epoch(device_id), self._profiles.box_readback_timestamp(device_id, source_dt)

    def _refresh_profile_status(self, device_id: str) -> ProfileStatus:
        status = self.profile_status(device_id)
        if status == self._last_profile_status.get(device_id):
            return status
        self._last_profile_status[device_id] = status
        self._twin_queue.set_profile_epoch(
            status.epoch if status.profile is not None else None, device_id=device_id,
        )
        if self._on_profile_change is not None:
            try:
                self._on_profile_change()
            except Exception:
                logger.exception("Could not publish local control profile state")
        return status

    def observe_box_profile(self, raw: bytes, session_id: str | None, device_id: str) -> int | None:
        """Update the gate before processing BOX event evidence or selecting a Setting."""
        counter = self._profiles.observe_box(raw, session_id)
        self._refresh_profile_status(device_id)
        if counter is not None:
            self._review_intervening_mode_frame(raw, device_id, session_id, counter)
        return counter

    def observe_cloud_profile(self, raw: bytes, session_id: str | None, device_id: str) -> None:
        """Track actual transparent Cloud→BOX traffic."""
        self._profiles.observe_cloud(raw, session_id)
        self._refresh_profile_status(device_id)

    def note_forwarded_clock_poll(self, raw: bytes | None, session_id: str | None) -> None:
        """Track only polls written on the actual upstream Cloud socket."""
        self._profiles.note_forwarded_clock_poll(raw, session_id)

    def _emit_result(self, setting: TwinSetting, result: str, *, source: str,
                     evidence: str, reason: str = "") -> None:
        """Emit one immutable outcome per admitted request without transport side effects."""
        identity = setting.audit_id
        if not identity:
            return
        with self._result_lock:
            if identity in self._terminal_results:
                return
            self._terminal_results.add(identity)
        event = {"result": result, "table": setting.table, "key": setting.key,
                 "value": deepcopy(setting.value), "source": source, "audit_id": identity,
                 "at": datetime.now(timezone.utc).isoformat(), "event_id": uuid4().hex,
                 "evidence": evidence, "reason": reason}
        if self._on_result is not None:
            try:
                self._on_result(event)
            except Exception:  # Result observers cannot break setting transport completion.
                logger.exception("Setting result callback failed for %s", identity)

    def _queue_dropped(self, setting: TwinSetting, reason: str) -> None:
        self._emit_result(setting, "dropped", source="local", evidence="queue", reason=reason)

    def _quarantine_overlaps(self, cloud: _CloudPendingSetting) -> None:
        """Keep ambiguous evidence quarantined even after competing requests retire."""
        retry = self._retry_pending.get(cloud.device_id)
        if retry is not None and retry.session_id == cloud.session_id:
            # A late valueless receipt could be for either the old local attempt or the new Cloud write.
            self._generic_reply_quarantine.add(cloud.session_id)
        local = self._local_inflight
        if local is not None and local.wire_dt is not None:
            same_reply = local.session_id == cloud.session_id and not cloud.reason_setting_seen
            same_event = (local.device_id == cloud.device_id
                          and (local.request.table, local.request.key) == (cloud.setting.table, cloud.setting.key)
                          and same_setting_value(local.request.value, cloud.setting.value))
            if same_reply:
                self._generic_reply_quarantine.add(local.session_id)
            if same_reply or same_event:
                self._local_inflight = replace(
                    local, reply_ambiguous=local.reply_ambiguous or same_reply,
                    event_ambiguous=local.event_ambiguous or same_event,
                )
                cloud.reply_ambiguous = cloud.reply_ambiguous or same_reply
                cloud.event_ambiguous = cloud.event_ambiguous or same_event
        for other in self._iter_cloud_pending():
            if other is cloud:
                continue
            if (other.session_id == cloud.session_id and not other.reason_setting_seen
                    and not cloud.reason_setting_seen):
                other.reply_ambiguous = cloud.reply_ambiguous = True
                self._generic_reply_quarantine.add(cloud.session_id)
            if (other.device_id == cloud.device_id
                    and (other.setting.table, other.setting.key) == (cloud.setting.table, cloud.setting.key)
                    and same_setting_value(
                                              other.setting.value, cloud.setting.value)):
                other.event_ambiguous = cloud.event_ambiguous = True

    def _event_tokens(self, device: str, table: str, key: str, value: Any,
                      stamp: datetime, event_id_set: int | None) -> tuple[tuple[str, ...], tuple[str, ...] | None]:
        try:
            number = Decimal(str(value))
            canonical = "number:" + ("0" if number == 0 else str(number.normalize()))
        except (InvalidOperation, ValueError, TypeError):
            canonical = "text:" + str(value)
        normalized = stamp.astimezone(timezone.utc) if stamp.tzinfo is not None else stamp
        base = (device, table, key, canonical, normalized.isoformat())
        counter = ((device, table, key, canonical, str(event_id_set))
                   if type(event_id_set) is int and event_id_set > 0 else None)
        return base, counter

    def _event_owner(self, device: str, table: str, key: str, value: Any,
                     stamp: datetime, event_id_set: int | None,
                     session_id: str | None, previous_value: str | None) -> _EventOwner | None:
        """Resolve one event across both owners without relying on wrapper call order."""
        base, counter = self._event_tokens(device, table, key, value, stamp, event_id_set)
        if counter is None:
            if base in self._consumed_event_bases:
                return None
        elif counter in self._consumed_event_counters or base in self._consumed_unqualified_events:
            return None
        candidates: list[_EventOwner] = []
        local = self._local_receipt_context(session_id)
        local_stamp = self._local_box_time(device, stamp.isoformat()) if local is not None else None
        if (local is not None and local.wire_dt is not None and not local.event_ambiguous
                and local.device_id == device and local.session_id == session_id
                and (local.request.table, local.request.key) == (table, key)
                and counter is not None
                and self.profile_status(device) == local.profile_status
                and local_stamp is not None
                and same_setting_value(local.request.value, value)
                and self._local_event_time_matches(local, local_stamp, event_id_set, previous_value, value)):
            candidates.append(_EventOwner("local", local))
        for cloud in self._iter_cloud_pending():
            if (not cloud.event_ambiguous and cloud.wire_dt is not None and cloud.device_id == device
                    and cloud.session_id == (session_id or None)
                    and (cloud.setting.table, cloud.setting.key) == (table, key)
                    and (stamp.tzinfo is None) == (cloud.wire_dt.tzinfo is None)
                    and stamp >= cloud.wire_dt
                    and same_setting_value(cloud.setting.value, value)):
                candidates.append(_EventOwner("cloud", cloud))
        return candidates[0] if len(candidates) == 1 else None

    def _local_event_time_matches(
        self, context: _LocalInflight, stamp: datetime, counter: int | None,
        previous_value: str | None, value: Any,
    ) -> bool:
        wire_dt = context.wire_dt
        if wire_dt is None or (stamp.tzinfo is None) != (wire_dt.tzinfo is None):
            return False
        if context.repeated_sa:
            return stamp >= wire_dt and self._fresh_local_event(context, counter)
        return stamp >= wire_dt or (
            self._fresh_local_event(context, counter)
            and self._qualified_early_event(context, stamp, previous_value, value)
        )

    def _consume_event(self, device: str, table: str, key: str, value: Any,
                       stamp: datetime, event_id_set: int | None) -> None:
        base, counter = self._event_tokens(device, table, key, value, stamp, event_id_set)
        self._consumed_event_bases.add(base)
        if counter is None:
            self._consumed_unqualified_events.add(base)
        else:
            self._consumed_event_counters.add(counter)
        if type(event_id_set) is int:
            self._consumed_box_counters[device] = max(
                self._consumed_box_counters.get(device, 0), event_id_set)

    def poll_timeouts(self) -> None:
        """Expire uncertain deliveries from the owner loop, including a silent BOX."""
        for device_id in tuple(self._last_profile_status):
            self._refresh_profile_status(device_id)
        self._expire_cloud_pending()
        self._expire_local_inflight()
        now = time.monotonic()
        for session, context in tuple(self._event_receipts.items()):
            if now >= self._local_deadline(context):
                self._event_receipts.pop(session, None)
        self._expire_waiting()
        for attempt in tuple(self._retry_pending.values()):
            self._queued_retry(attempt)

    def observe_box_frame(self, device_id: str, id_set: int | None,
                          source_dt: str | None, *, session_id: str | None,
                          received_at: float | None = None) -> None:
        """Observe validated inbound BOX counters after matching current events."""
        stamp = self._local_box_time(device_id, source_dt)
        if not device_id or type(id_set) is not int or id_set <= 0 or stamp is None:
            return
        previous = self._box_observations.get(device_id)
        epoch = previous.epoch if previous is not None else 0
        if received_at is None:
            received_at = time.monotonic()
        clock_observed_at: float | None = received_at
        clock_epoch = self._profiles.box_clock_epoch(device_id)
        earlier_clock = None
        if previous is not None:
            changed_domain = (session_id != previous.session_id
                              or clock_epoch != previous.clock_epoch
                              or (stamp.tzinfo is None) != (previous.source_dt.tzinfo is None))
            if id_set == previous.highwater and not changed_domain:
                if stamp > previous.latest_source_dt:
                    self._box_observations[device_id] = replace(previous, latest_shared_source_dt=stamp)
                return
            if id_set < previous.highwater or changed_domain:
                epoch += 1  # Invalidate current proof; never infer a safe clock/counter reset.
            if id_set <= previous.highwater:
                clock_observed_at = None
                id_set = previous.highwater
            elif not changed_domain and previous.received_at is not None:
                earlier_clock = previous.earlier_clock
                if (earlier_clock is None or received_at - previous.received_at > _RECEIPT_CLOCK_SKEW.total_seconds()
                        or received_at - earlier_clock[1] > _LOCAL_ACK_TIMEOUT_S):
                    earlier_clock = (previous.source_dt, previous.received_at)
        self._box_observations[device_id] = _BoxObservation(
            id_set, epoch, session_id, stamp, clock_observed_at, clock_epoch, earlier_clock,
        )

    def _local_event_epoch_current(self, context: _LocalInflight, event_id_set: int) -> bool:
        identity = self._cloud_pending_key(context.device_id, context.request.table, context.request.key)
        return (
            event_id_set > self._consumed_box_counters.get(context.device_id, 0)
            and context.session_id not in self._cloud_legacy_sessions
            and self._profiles.box_clock_epoch(context.device_id) == context.box_clock_epoch
            and self._cloud_generations[identity] == context.cloud_generation
        )

    def _fresh_local_event(self, context: _LocalInflight, event_id_set: int | None) -> bool:
        if type(event_id_set) is not int or not self._local_event_epoch_current(context, event_id_set):
            return False
        baseline = context.wire_box
        current = self._box_observations.get(context.device_id)
        if current is None:
            return baseline is None
        return event_id_set > current.highwater and (baseline is None or current.epoch == baseline.epoch)

    def _qualified_early_event(self, context: _LocalInflight, stamp: datetime,
                               previous_value: str | None, value: Any) -> bool:
        """Use a live native BOX timestamp when the event falls outside ordinary rounding."""
        baseline = context.wire_box
        current = self._box_observations.get(context.device_id)
        if (baseline is None or current is None or context.wire_dt is None or context.injected_at is None
                or baseline.received_at is None or context.session_id not in self._used_local_sessions
                or baseline.session_id != context.session_id or current.session_id != context.session_id):
            return False
        now = time.monotonic()
        if now < context.injected_at:
            return False
        if context.wire_dt - stamp <= _RECEIPT_CLOCK_SKEW and now < self._local_deadline(context):
            return True
        if (previous_value is None or not previous_value.strip() or same_setting_value(previous_value, value)
                or baseline.earlier_clock is None or context.injected_wall_dt is None
                or stamp.tzinfo is not None or baseline.source_dt.tzinfo is not None):
            return False
        elapsed = context.injected_at - baseline.received_at
        earlier_dt, earlier_at = baseline.earlier_clock
        span = baseline.received_at - earlier_at
        if not (0 <= elapsed <= _LOCAL_ACK_TIMEOUT_S
                and _RECEIPT_CLOCK_SKEW.total_seconds() < span <= _LOCAL_ACK_TIMEOUT_S):
            return False
        # Source time must advance with receipt time across separate native samples.
        drift = baseline.source_dt - earlier_dt - timedelta(seconds=span)
        if abs(drift) > _RECEIPT_CLOCK_SKEW:
            return False
        projected = baseline.source_dt + timedelta(seconds=elapsed)
        source_floor = context.injected_wall_dt - _NATIVE_EVENT_CLOCK_LAG
        source_ceiling = context.injected_wall_dt + _RECEIPT_CLOCK_SKEW
        earlier_projection = projected - drift
        if not (source_floor <= projected <= source_ceiling
                and source_floor <= earlier_projection <= source_ceiling):
            return False
        return stamp >= max(source_floor, max(projected, earlier_projection) - _RECEIPT_CLOCK_SKEW)

    def _load_counters(self) -> dict[str, _CounterState]:
        path = self._counter_state_path
        if path is None:
            return {}
        try:
            with path.open("rb") as stream:
                raw = stream.read(65_537)
            if len(raw) > 65_536:
                raise ValueError("Counter state is too large")
            snapshot = json.loads(raw)
            if (not isinstance(snapshot, dict) or snapshot.get("version") != 1
                    or not isinstance(snapshot.get("devices"), dict)):
                raise ValueError("Unsupported counter state")
            counters = {}
            for device, state in snapshot["devices"].items():
                if not isinstance(state, dict):
                    raise ValueError("Invalid counter entry")
                msg_id, id_set = state.get("msg_id"), state.get("id_set")
                if ((msg_id is not None and not self._valid_counter(msg_id, _MAX_MSG_ID))
                        or (id_set is not None and not self._valid_counter(id_set, _MAX_ID_SET))):
                    raise ValueError("Counter outside its wire range")
                counters[device] = _CounterState(msg_id, id_set)
            return counters
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, RecursionError):
            logger.warning("Could not restore outbound Setting counters from %s", path, exc_info=True)
            return {}

    @staticmethod
    def _valid_counter(value: int | None, maximum: int) -> bool:
        return type(value) is int and 0 < value <= maximum

    def _store_counters(self, device_id: str, state: _CounterState) -> None:
        if self._counters.get(device_id) == state:
            return
        path = self._counter_state_path
        if path is not None:
            counters = {**self._counters, device_id: state}
            snapshot = {"version": 1, "devices": {
                device: {"msg_id": value.msg_id, "id_set": value.id_set}
                for device, value in counters.items()
            }}
            temporary_path = None
            try:
                with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                        prefix=f".{path.name}.", delete=False) as temporary:
                    temporary_path = Path(temporary.name)
                    json.dump(snapshot, temporary, separators=(",", ":"))
                    temporary.flush()
                    os.fsync(temporary.fileno())
                os.replace(temporary_path, path)
                parent_fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(parent_fd)
                finally:
                    os.close(parent_fd)
            except OSError as exc:
                raise ValueError("Could not persist outbound Setting counters") from exc
            finally:
                if temporary_path is not None:
                    try:
                        temporary_path.unlink(missing_ok=True)
                    except OSError:
                        logger.warning("Could not remove temporary outbound Setting counter state")
        self._counters[device_id] = state

    def _observe_counters(self, device_id: str, msg_id: int | None, id_set: int | None) -> None:
        current = self._unsaved_counters.get(device_id) or self._counters.get(device_id, _CounterState())
        updated = _CounterState(
            max(msg_id or 0, current.msg_id or 0) or None,
            max(id_set or 0, current.id_set or 0) or None,
        )
        if updated == current and device_id not in self._unsaved_counters:
            return
        try:
            self._store_counters(device_id, updated)
        except ValueError:
            self._unsaved_counters[device_id] = updated
            raise
        self._unsaved_counters.pop(device_id, None)

    def observe_id_set(self, id_set: int | None, device_id: str = "") -> None:
        if self._valid_counter(id_set, _MAX_ID_SET):
            self._observe_counters(device_id, None, id_set)

    def observe_msg_id(self, msg_id: int | None, device_id: str = "") -> None:
        if self._valid_counter(msg_id, _MAX_MSG_ID):
            self._observe_counters(device_id, msg_id, None)

    @staticmethod
    def _allocate_id_set(state: _CounterState, now_epoch: int) -> int:
        next_id = max(now_epoch - 2, (state.id_set or 0) + 1)
        if next_id > now_epoch or next_id > _MAX_ID_SET:
            raise ValueError("Cannot allocate a non-future ID_Set")
        return next_id

    @staticmethod
    def _allocate_msg_id(state: _CounterState) -> int:
        if state.msg_id is None:
            raise ValueError("Local control requires an observed message counter")
        if state.msg_id >= _MAX_MSG_ID:
            raise ValueError("Outbound Setting message counter exhausted")
        return state.msg_id + 1

    def next_id_set(self, device_id: str = "") -> int:
        current = self._counters.get(device_id, _CounterState())
        offset = timedelta(seconds=self._profiles.box_clock_offset(device_id))
        next_id = self._allocate_id_set(current, int((datetime.now(timezone.utc) + offset).timestamp()))
        self._store_counters(device_id, replace(current, id_set=next_id))
        return next_id

    def next_msg_id(self, device_id: str = "") -> int:
        current = self._counters.get(device_id, _CounterState())
        next_id = self._allocate_msg_id(current)
        self._store_counters(device_id, replace(current, msg_id=next_id))
        return next_id

    def _make_parent_record(self, setting: TwinSetting, device_id: str) -> Any:
        record = make_incoming_record(
            device_id=device_id,
            table=setting.table,
            key=setting.key,
            raw_text=setting.raw_text,
            value=setting.value,
            msg_id=setting.msg_id,
            id_set=setting.id_set,
        )
        record.audit_id = setting.audit_id
        return record

    def _record_audit_step(
        self,
        setting: TwinSetting,
        device_id: str,
        step: SettingStep,
        *,
        result: SettingResult | None = None,
        confirmed_value: Any = None,
        raw_text: str | None = None,
        session_id: str = "",
    ) -> None:
        if self._telemetry_collector is None or not setting.audit_id:
            return
        is_terminal = step in TERMINAL_STEPS and result != SettingResult.PENDING
        if is_terminal:
            existing = self._recorded_terminal.get(setting.audit_id)
            if existing is not None and not is_stronger_ack(step, existing):
                return
            self._recorded_terminal[setting.audit_id] = step
        parent = self._make_parent_record(setting, device_id)
        record = make_step_record(
            parent,
            step,
            result=result,
            confirmed_value=confirmed_value,
            raw_text=raw_text,
            session_id=session_id,
        )
        self._telemetry_collector.record_setting_audit_step(record)

    @staticmethod
    def _cloud_pending_key(device_id: str, table: str, key: str) -> tuple[str, str, str]:
        return device_id, table, key

    def _iter_cloud_pending(self) -> list[_CloudPendingSetting]:
        entries: list[_CloudPendingSetting] = []
        for queue in self._cloud_pending.values():
            entries.extend(queue)
        return entries

    def _remove_cloud_pending(self, pending: _CloudPendingSetting) -> None:
        queue_key = self._cloud_pending_key(
            pending.device_id,
            pending.setting.table,
            pending.setting.key,
        )
        queue = self._cloud_pending.get(queue_key)
        if queue is None:
            return
        try:
            queue.remove(pending)
        except ValueError:
            return
        if not queue:
            self._cloud_pending.pop(queue_key, None)

    def _oldest_cloud_pending(self, device_id: str | None = None) -> _CloudPendingSetting | None:
        candidates = [
            pending
            for pending in self._iter_cloud_pending()
            if device_id is None or pending.device_id == device_id
        ]
        if not candidates:
            return None
        return min(candidates, key=lambda pending: pending.tracked_at)

    def _expire_cloud_pending(self, now: float | None = None) -> None:
        if now is None:
            now = time.monotonic()
        for pending in list(self._iter_cloud_pending()):
            if pending.reason_setting_seen and pending.reason_setting_at is not None:
                if now - pending.reason_setting_at >= self._cloud_observation_timeout_s:
                    self._record_audit_step(
                        pending.setting, pending.device_id, SettingStep.READBACK_UNCONFIRMED,
                        session_id=pending.session_id or "",
                    )
                    self._remove_cloud_pending(pending)
            elif now - pending.tracked_at >= self._cloud_observation_timeout_s:
                self._record_audit_step(
                    pending.setting,
                    pending.device_id,
                    SettingStep.TIMEOUT,
                )
                self._generic_reply_quarantine.add(pending.session_id)
                self._emit_result(pending.setting, "timeout", source="cloud",
                                  evidence="no_ack", reason="inflight_timeout")
                self._remove_cloud_pending(pending)

    def _finish_local(self) -> bool:
        context = self._local_inflight
        if context is None:
            return False
        self._twin_queue.remove_if_current(context.request.source)
        self._twin_queue.release_sent(context.request.source)
        self._clear_global_inflight()
        return True

    def _expire_waiting(self) -> None:
        cloud = self._oldest_cloud_pending() if self._inflight_device_id is None else None
        blocked = cloud.device_id if cloud is not None else self._inflight_device_id
        self._twin_queue.expire_waiting(blocked_device_id=blocked)

    def _forget_session_timer(self, session_id: str) -> None:
        for device, timer in tuple(self._timer_acks.items()):
            if timer.context.session_id == session_id:
                del self._timer_acks[device]

    def _local_deadline(self, context: _LocalInflight) -> float:
        start = context.injected_at if context.injected_at is not None else context.selected_at
        return start + self._inflight_timeout_s

    def _queued_retry(self, attempt: _LocalInflight) -> TwinSetting | None:
        request = attempt.request
        queued = self._twin_queue.get(request.table, request.key, device_id=attempt.device_id)
        if queued is not None and queued.retried and queued.audit_id == request.audit_id:
            return queued
        if self._retry_pending.get(attempt.device_id) is attempt:
            del self._retry_pending[attempt.device_id]
        return None

    def _local_receipt_context(self, session_id: str | None) -> _LocalInflight | None:
        active = self._local_inflight
        if active is not None and active.session_id == session_id:
            return active
        for attempt in tuple(self._retry_pending.values()):
            if attempt.session_id == session_id and self._queued_retry(attempt) is not None:
                return attempt
        return None

    def _cancel_queued_retry(self, attempt: _LocalInflight) -> bool:
        queued = self._queued_retry(attempt)
        if queued is None or not self._twin_queue.remove_if_current(queued):
            return False
        self._retry_pending.pop(attempt.device_id, None)
        return True

    def _retry_current_request(self, attempt: _LocalInflight) -> bool:
        request = attempt.request
        identity = self._cloud_pending_key(attempt.device_id, request.table, request.key)
        return (attempt.cloud_generation == self._cloud_generations[identity]
                and not attempt.reply_ambiguous
                and self.profile_status(attempt.device_id) == attempt.profile_status
                and self._twin_queue.retry_once(request.source))

    def _expire_local_inflight(self) -> None:
        context = self._local_inflight
        if context is None:
            return
        if context.wire_dt is None and not self._twin_queue.is_current(context.request.source):
            self._finish_local()
            return
        if time.monotonic() < self._local_deadline(context):
            return
        request = context.request
        setting = request.as_setting()
        if context.wire_dt is None:
            self._record_audit_step(setting, context.device_id, SettingStep.SESSION_CLEARED,
                                    result=SettingResult.PENDING, session_id=context.session_id or "")
            self._clear_global_inflight()
            return
        if (context.injected_at is not None and (request.table, request.key) not in _TRIGGER_ONLY_SETTINGS
                and self._retry_current_request(context)):
            self._record_audit_step(setting, context.device_id, SettingStep.TIMEOUT,
                                    result=SettingResult.PENDING, session_id=context.session_id or "")
            self._retry_pending[context.device_id] = context
            if (context.session_id is not None and context.session_id in self._used_local_sessions
                    and context.online_poll is not None):
                # The next distinct poll can reuse this socket. Its reply must prove freshness.
                previous = self._online_receipts.get(context.session_id)
                self._online_receipts[context.session_id] = _OnlineReceipt(
                    context.online_poll, context.device_id, context.profile_status, context.wire_dt,
                    retry_audit_id=setting.audit_id,
                    replayed_targets=previous.replayed_targets if previous is not None else frozenset(),
                )
            self._clear_global_inflight()
            logger.info("Local Setting ACK timed out: %s:%s; retry once on the next valid poll",
                        request.table, request.key)
            return
        self._fence_expired_local_receipt(context)
        logger.warning("TwinDelivery: local inflight timeout for %s:%s", request.table, request.key)
        self._record_audit_step(setting, context.device_id, SettingStep.TIMEOUT,
                                session_id=context.session_id or "")
        self._emit_result(setting, "timeout", source="local", evidence="no_ack", reason="inflight_timeout")
        self._finish_local()

    def _fence_expired_local_receipt(self, context: _LocalInflight) -> None:
        if context.session_id is None or context.session_id not in self._used_local_sessions:
            return
        self._generic_reply_quarantine.add(context.session_id)
        self._remember_terminal_local_timeout(context.session_id, context)
        if (context.request.table, context.request.key) == _READBACK_SETTING:
            self._remember_readback_slot(context)

    def _remember_terminal_local_timeout(self, session_id: str, context: _LocalInflight) -> None:
        request = context.request
        if (context.injected_at is not None and context.online_poll is not None and request.retried
                and (request.table, request.key) not in _TRIGGER_ONLY_SETTINGS):
            self._terminal_local_timeouts[session_id] = request

    def can_renew_local_session(self, device_id: str, session_id: str) -> bool:
        """Check whether new work warrants retiring a socket after an exhausted local retry."""
        expired = self._terminal_local_timeouts.get(session_id)
        if (expired is None or expired.device_id != device_id or not self._box_writes_enabled
                or self._local_inflight is not None or self._cloud_legacy_sessions
                or self._oldest_cloud_pending(device_id) is not None):
            return False
        pending = self._twin_queue.get_pending(device_id=device_id, unsent_only=True)
        return bool(pending and self._qualified_renewal_request(pending[0], expired))

    def _qualified_renewal_request(self, request: TwinSetting, expired: _SelectedRequest) -> bool:
        target = request.table, request.key
        if request.retried or request.audit_id == expired.audit_id:
            return False
        status = self.profile_status(request.device_id)
        if status.profile is None or status.epoch != request.profile_epoch:
            return False
        if request.table == "proxy_control" or not is_setting_allowed(*target, power_limits=self._power_limits):
            return False
        valid, normalized, _ = validate_setting_value(*target, request.value, power_limits=self._power_limits)
        same_target_and_value = target == (expired.table, expired.key) and same_setting_value(normalized, expired.value)
        return (valid and not same_target_and_value and self._renewal_counters_available(request.device_id)
                and self._twin_queue.is_current(request))

    def _renewal_counters_available(self, device_id: str) -> bool:
        counters = self._counters.get(device_id, _CounterState())
        offset = timedelta(seconds=self._profiles.box_clock_offset(device_id))
        wire_epoch = int((datetime.now(timezone.utc) + offset).timestamp())
        try:
            self._allocate_msg_id(counters)
            self._allocate_id_set(counters, wire_epoch)
        except ValueError:
            return False
        return True

    def _reject_local(self, source: TwinSetting, device_id: str,
                      session_id: str | None, reason: str, *, disposition: str = "validation") -> None:
        logger.warning("Local control rejected before send: %s", reason)
        self._record_audit_step(source, device_id, SettingStep.REJECTED_VALIDATION,
                                session_id=session_id or "")
        self._twin_queue.discard(source, disposition)

    def discard_unsent(self, setting: TwinSetting, reason: str) -> None:
        """Clean up an aborted automatic request without affecting manual intent."""
        self._twin_queue.discard(setting, reason)
        context = self._local_inflight
        if context is not None and context.request.source is setting and context.wire_dt is None:
            self._finish_local()

    def record_poll_skip(
        self, device_id: str, session_id: str | None, reason: str, *, stage: str = "delivery",
    ) -> None:
        """Log a blocked manual request while preserving idle poll silence."""
        self._record_poll_skip(device_id, session_id, reason, stage=stage)

    def record_readback_poll_skip(
        self, device_id: str, session_id: str | None, reason: str, *, stage: str = "delivery",
    ) -> None:
        """Explain a due automatic readback even before it enters the queue."""
        self._record_poll_skip(device_id, session_id, reason, stage=stage, readback_due=True)

    def _record_poll_skip(
        self, device_id: str, session_id: str | None, reason: str, *, stage: str = "delivery",
        readback_due: bool = False,
    ) -> None:
        """Log the blocker while local work exists, without expiring or selecting anything."""
        if not logger.isEnabledFor(logging.INFO):
            return
        pending = next(iter(self._twin_queue.get_pending(device_id=device_id, unsent_only=True)), None)
        local = self._local_inflight
        audit_id = self._poll_skip_audit_id(device_id, pending, local, readback_due)
        if audit_id is None:
            return
        key = (device_id, stage, reason)
        now = time.monotonic()
        previous = self._poll_skip_logs.get(key)
        if previous is not None and previous[0] == audit_id and now - previous[1] < _POLL_SKIP_LOG_INTERVAL_S:
            return
        self._poll_skip_logs[key] = (audit_id, now)
        self._poll_skip_logs.move_to_end(key)
        if len(self._poll_skip_logs) > _POLL_SKIP_LOG_KEYS:
            self._poll_skip_logs.popitem(last=False)
        logger.info(
            "Setting poll skipped stage=%s reason=%s box_id=%s session=%s target=%s inflight=%s",
            stage, reason, self._poll_log_label(device_id), self._poll_log_label(session_id or "-"),
            self._poll_target_label(pending, readback_due),
            self._poll_inflight_label(device_id, local),
        )

    @staticmethod
    def _poll_skip_audit_id(
        device_id: str, pending: TwinSetting | None, local: _LocalInflight | None, readback_due: bool,
    ) -> str | None:
        if pending is not None:
            return pending.audit_id
        if local is not None and local.device_id == device_id:
            return local.request.audit_id
        return "readback" if readback_due else None

    def _poll_target_label(self, pending: TwinSetting | None, readback_due: bool) -> str:
        if pending is not None:
            return self._poll_log_label(pending.table, pending.key)
        return self._poll_log_label(*_READBACK_SETTING) if readback_due else "-"

    @staticmethod
    def _poll_log_label(*parts: str) -> str:
        # Cloud table and key are wire data, not trusted log fields.
        return ":".join(ascii(part[:64])[1:-1].replace(" ", r"\x20") for part in parts)

    def _poll_inflight_label(self, device_id: str, local: _LocalInflight | None) -> str:
        if local is not None:
            return self._poll_log_label("local", local.request.table, local.request.key)
        cloud = self._oldest_cloud_pending(device_id)
        if cloud is not None:
            return self._poll_log_label("cloud", cloud.setting.table, cloud.setting.key)
        return "cloud:legacy" if self._cloud_legacy_sessions else "-"

    def _poll_ownership_blocker(
        self, device_id: str, slot: _PollSlot,
    ) -> str | None:
        if not self._box_writes_enabled:
            return "writes_disabled"
        if self._local_inflight is not None:
            return "local_setting_inflight"
        if self.is_cloud_inflight(device_id):
            return "cloud_setting_inflight"
        if slot.session_id is None:
            return None
        if slot.blocked_for_writes(self._generic_reply_quarantine):
            return "reply_quarantine"
        if slot.session_id in self._used_local_sessions and slot.previous is None:
            return "missing_session_receipt"
        return None

    @staticmethod
    def _receipt_poll_blocker(
        slot: _PollSlot, online_poll: bytes | None, device_id: str, status: ProfileStatus,
    ) -> str | None:
        previous = slot.previous
        if previous is None:
            return None
        if online_poll is None:
            return "receipt_requires_online_poll"
        if slot.repeats_receipt(online_poll):
            return "duplicate_poll"
        if (previous.device_id, previous.profile_status) != (device_id, status):
            return "receipt_context_changed"
        return None

    @staticmethod
    def _readback_slot_open(
        previous: _OnlineReceipt | None, pending: list[TwinSetting], readback_due: bool,
    ) -> bool:
        if not readback_due or previous is None or not previous.readback_only:
            return False
        if not pending:
            return True
        head = pending[0]
        return (head.table, head.key, head.value) == _READBACK_TRIGGER

    @staticmethod
    def _counter_poll_blocker(counters: _CounterState) -> str:
        if counters.msg_id is None:
            return "msg_id_missing"
        if counters.msg_id >= _MAX_MSG_ID:
            return "msg_id_exhausted"
        return "id_set_unavailable"

    async def deliver_pending(
        self,
        device_id: str,
        session_id: str | None = None,
        *,
        admit_if_idle: Callable[[], bool] | None = None,
        online_poll: bytes | None = None,
        buffered_reply: bool = False,
    ) -> list[TwinSetting]:
        """Select at most one admitted request; never reselect uncertain inflight writes."""
        self._expire_local_inflight()
        self._expire_waiting()
        previous = self._online_receipts.get(session_id) if session_id is not None else None
        pending = self._twin_queue.get_pending(device_id=device_id, unsent_only=True)
        readback_due = admit_if_idle is not None
        readback_only = self._readback_slot_open(previous, pending, readback_due)
        slot = _PollSlot(session_id, previous, readback_only)
        blocker = self._poll_ownership_blocker(device_id, slot)
        if blocker is not None:
            self._record_poll_skip(device_id, session_id, blocker, readback_due=readback_due)
            return []
        status = self._refresh_profile_status(device_id)
        blocker = self._receipt_poll_blocker(slot, online_poll, device_id, status)
        if blocker is not None:
            self._record_poll_skip(device_id, session_id, blocker, readback_due=readback_due)
            return []
        if previous is not None and previous.retry_audit_id is not None and buffered_reply:
            self.record_poll_skip(device_id, session_id, "buffered_previous_receipt")
            return []
        if (previous is not None and previous.retry_audit_id is not None
                and (not pending or pending[0].audit_id != previous.retry_audit_id)):
            self.record_poll_skip(device_id, session_id, "retry_receipt_reserved")
            return []  # An unresolved attempt may only share this socket with its own replay.
        counters = self._counters.get(device_id, _CounterState())
        offset = timedelta(seconds=self._profiles.box_clock_offset(device_id))
        wire_epoch = int((datetime.now(timezone.utc) + offset).timestamp())
        if not pending and admit_if_idle is not None and status.profile is not None:
            pending = self._admit_pending_readback(device_id, session_id, counters, wire_epoch, admit_if_idle)
        if not pending:
            return []
        source = pending[0]
        if readback_only and (source.table, source.key, source.value) != _READBACK_TRIGGER:
            return []
        if source.table == "proxy_control" or not is_setting_allowed(
            source.table, source.key, power_limits=self._power_limits,
        ):
            self.record_poll_skip(device_id, session_id, "outside_write_policy")
            self._reject_local(source, device_id, session_id, "Setting is outside local write policy")
            return []
        ok, normalized, reason = validate_setting_value(
            source.table, source.key, source.value, power_limits=self._power_limits,
        )
        if not ok:
            self.record_poll_skip(device_id, session_id, "invalid_setting_value")
            self._reject_local(source, device_id, session_id, reason)
            return []
        if status.profile is None:
            self.record_poll_skip(device_id, session_id, "profile_unready")
            self._reject_local(source, device_id, session_id, status.reason, disposition="profile_unready")
            return []
        if source.profile_epoch != status.epoch:
            self.record_poll_skip(device_id, session_id, "profile_epoch_changed")
            self._reject_local(source, device_id, session_id, "Request predates current ver proof",
                               disposition="profile_epoch_changed")
            return []
        try:
            self._allocate_msg_id(counters)
            next_id_set = self._allocate_id_set(counters, wire_epoch)
        except ValueError as exc:
            logger.debug("TwinDelivery: waiting for valid outbound counters: %s", exc)
            self.record_poll_skip(device_id, session_id, self._counter_poll_blocker(counters))
            return []
        if (previous is not None
                and czech_local_datetime_from_epoch(next_id_set) - offset - _RECEIPT_CLOCK_SKEW <= previous.stamp):
            self.record_poll_skip(device_id, session_id, "receipt_clock_fence")
            return []
        if not self._twin_queue.is_current(source):
            self.record_poll_skip(device_id, session_id, "queue_replaced")
            return []
        request = _SelectedRequest.capture(source, normalized)
        now = time.monotonic()
        repeated_sa = session_id in self._online_sa_sessions and (source.table, source.key) == _READBACK_SETTING
        self._local_inflight = _LocalInflight(
            request, device_id, now, session_id, status, online_poll=online_poll, readback_only=readback_only,
            repeated_sa=repeated_sa, requires_timer_pair=slot.follows_timer,
        )
        self._inflight_key = (request.table, request.key)
        self._inflight_device_id = device_id
        self._inflight_since = now
        if session_id is not None:
            self._session_inflight[session_id] = (request.table, request.key, now)
        selected = request.as_setting()
        self._record_audit_step(selected, device_id, SettingStep.DELIVER_SELECTED,
                                session_id=session_id or "")
        logger.info("TwinDelivery: selected %s:%s=%s (device=%s, session=%s)",
                    request.table, request.key, request.value, device_id, session_id)
        return [selected]

    def release_unsent_selection(self, setting: TwinSetting, session_id: str | None) -> None:
        """Release a guarded pre-wire selection and leave its queue entry available."""
        selected = self._local_inflight
        if (selected is not None and selected.wire_dt is None and selected.session_id == session_id
                and selected.request.as_setting() == setting):
            self._finish_local()

    def _admit_pending_readback(
        self, device_id: str, session_id: str | None, counters: _CounterState, wire_epoch: int,
        admit_if_idle: Callable[[], bool],
    ) -> list[TwinSetting]:
        """Check outbound counter capacity before asking the scheduler to enqueue."""
        try:
            self._allocate_msg_id(counters)
            self._allocate_id_set(counters, wire_epoch)
        except ValueError:
            self.record_readback_poll_skip(device_id, session_id, self._counter_poll_blocker(counters))
            return []
        if admit_if_idle():
            return self._twin_queue.get_pending(device_id=device_id, unsent_only=True)
        self.record_readback_poll_skip(device_id, session_id, "readback_admission_deferred")
        return []

    @staticmethod
    def _device_time(value: Any) -> datetime | None:
        if not isinstance(value, str) or not value.strip():
            return None
        try:
            return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            try:
                return datetime.strptime(value.strip(), "%d.%m.%Y %H:%M:%S")
            except ValueError:
                return None

    def _local_box_time(self, device_id: str, value: str | None) -> datetime | None:
        """Express a timestamp from the BOX protocol clock in the proxy clock."""
        stamp = self._device_time(value)
        if stamp is None or value is None:
            return None
        offset = self._profiles.box_clock_offset(device_id)
        if not offset:
            return stamp
        if self._profiles.box_timestamp(device_id, value) is None:
            return None
        return stamp - timedelta(seconds=offset)

    def build_local_frame(self, setting: TwinSetting, session_id: str | None) -> bytes:
        """Serialize the selected request with its immutable outbound profile."""
        context = self._wire_context(setting, session_id)
        profile = context.profile_status.profile
        if profile is None:
            raise ValueError("Missing outbound ver proof")
        if context.wire_counters is not None:
            raise ValueError("The selected request already has reserved wire counters")
        current = self._counters.get(context.device_id, _CounterState())
        offset = timedelta(seconds=self._profiles.box_clock_offset(context.device_id))
        wire_now = datetime.now(timezone.utc) + offset
        id_set = self._allocate_id_set(current, int(wire_now.timestamp()))
        msg_id = self._allocate_msg_id(current)
        reserved = _CounterState(msg_id, id_set)
        self._store_counters(context.device_id, reserved)
        self._local_inflight = replace(context, wire_counters=reserved)
        return build_setting_frame(
            device_id=context.device_id, table=setting.table, key=setting.key,
            value=setting.value, id_set=id_set, msg_id=msg_id, profile=profile,
            include_tto=context.profile_status.include_tto, wire_now=wire_now,
        )

    def _wire_context(self, setting: TwinSetting, session_id: str | None) -> _LocalInflight:
        context = self._local_inflight
        if (not self._box_writes_enabled or context is None or setting != context.request.as_setting()
                or context.session_id != session_id or context.wire_dt is not None):
            raise ValueError("Wire binding requires the exact unbound local request and sender session")
        if self._refresh_profile_status(context.device_id) != context.profile_status:
            self._reject_local(context.request.source, context.device_id, session_id,
                               "Profile changed before serialization", disposition="profile_epoch_changed")
            self._finish_local()
            raise ValueError("Profile changed before serialization")
        if not self._twin_queue.is_current(context.request.source):
            self._finish_local()
            raise ValueError("Selected manual request was replaced or cleared before send")
        return context

    def bind_local_wire(self, setting: TwinSetting, frame_bytes: bytes,
                        session_id: str | None = None, *, retain_receipt: bool = False) -> None:
        """Bind the actual serialized device DT before writing to the selected socket."""
        context = self._wire_context(setting, session_id)
        profile = context.profile_status.profile
        if profile is None:
            raise ValueError("Missing outbound ver proof")
        fields = native_frame_fields(frame_bytes, allow_repeated_identity=False)
        ver_at = frame_bytes.find(b"<ver>")
        if (fields is None or ver_at <= 7
                or fields.get("ver") != f"{profile.compute(frame_bytes[7:ver_at]):05d}"):
            raise ValueError("Serialized Setting does not match the qualified wire profile")
        reserved = context.wire_counters
        if reserved is None:
            raise ValueError("Serialized Setting has no reserved wire counters")
        required = {"ID_Device": context.device_id, "TblName": setting.table,
                    "TblItem": setting.key, "Reason": "Setting",
                    "ID": str(reserved.msg_id), "ID_Set": str(reserved.id_set)}
        if any(fields.get(key) != expected for key, expected in required.items()):
            raise ValueError("Serialized setting identity does not match the selected local request")
        tto_tags = [key for key in fields if key in {"TTO_P", "TTO_E"}]
        expected_tto_tags = ["TTO_P", "TTO_E"] if context.profile_status.include_tto else []
        if tto_tags != expected_tto_tags:
            raise ValueError("Serialized setting layout does not match the qualified profile")
        if not same_setting_value(context.request.value, fields.get("NewValue")):
            raise ValueError("Serialized setting value is invalid")
        stamp = self._local_box_time(context.device_id, fields.get("DT"))
        if stamp is None:
            raise ValueError("Serialized setting requires a parseable device DT")
        previous = self._online_receipts.get(session_id) if session_id is not None else None
        if previous is not None and stamp - _RECEIPT_CLOCK_SKEW <= previous.stamp:
            raise ValueError("New Setting time must be later than the prior BOX receipt")
        if not self._twin_queue.mark_sent(context.request.source):
            self._finish_local()
            raise ValueError("Selected manual request was replaced or cleared before send")
        self._consume_poll_slot(context, previous)
        self._timer_acks.pop(context.device_id, None)
        identity = self._cloud_pending_key(context.device_id, setting.table, setting.key)
        clock_epoch = self._profiles.box_clock_epoch(context.device_id)
        observation = self._box_observations.get(context.device_id)
        if observation is not None and (observation.session_id != session_id or observation.clock_epoch != clock_epoch):
            observation = None
        self._local_inflight = replace(context, wire_dt=stamp, retain_receipt=retain_receipt,
                                       wire_box=observation,
                                       box_clock_epoch=clock_epoch,
                                       cloud_revision=self._archive_cloud_revision[context.device_id],
                                       cloud_generation=self._cloud_generations[identity],
                                       legacy_cloud_generation=self._legacy_cloud_generation)
        previous_attempt = self._retry_pending.get(context.device_id)
        if previous_attempt is not None and self._queued_retry(previous_attempt) is context.request.source:
            del self._retry_pending[context.device_id]
        for cloud in self._iter_cloud_pending():
            self._quarantine_overlaps(cloud)
        self._profiles.note_local_send(session_id)

    def _consume_poll_slot(self, context: _LocalInflight, previous: _OnlineReceipt | None) -> None:
        if context.session_id is None:
            return
        if previous is not None and context.readback_only:
            self._online_receipts[context.session_id] = replace(previous, readback_only=False)
        self._used_local_sessions.add(context.session_id)

    def valid_local_poll(self, raw: bytes, device_id: str) -> bool:
        """Qualify the poll with the current proof before opening a write slot."""
        status = self._refresh_profile_status(device_id)
        return self._box_writes_enabled and qualified_poll(raw, device_id, status)

    def local_wire_deadline(self, session_id: str | None) -> float | None:
        """Expose the existing deadline for an offline socket waiting for its reply."""
        context = self._local_inflight
        if session_id is not None and (context is None or context.session_id != session_id):
            context = self._event_receipts.get(session_id)
        if context is None or context.wire_dt is None or context.session_id != session_id:
            return None
        return self._local_deadline(context)

    def local_protocol_reply(self, raw: bytes, session_id: str | None) -> dict[str, str] | None:
        """Qualify the reply against the bound Setting and previous receipt."""
        retained = self._event_receipts.get(session_id) if session_id is not None else None
        self._expire_local_inflight()
        self._expire_waiting()
        context = self._reply_receipt_context(session_id, retained)
        if context is None or context.wire_dt is None:
            return None
        profile = context.profile_status.profile
        fields = parse_setting_reply(raw, context.device_id, profile) if profile is not None else None
        if fields is None or context.wire_counters is None:
            return None
        table, key = context.request.table, context.request.key
        if not self._reply_fields_match(fields, table, key, context.wire_counters):
            return None
        result = fields["Result"]
        if retained is not None and result != "ACK":
            return None
        named = self._reply_names_setting(fields, table, key)
        if fields.get("Reason") != "Setting" and not named:
            return None
        previous = self._online_receipts.get(session_id) if session_id is not None else None
        has_wire_echo = "ID" in fields or "ID_Set" in fields
        if context.requires_wire_echo and not has_wire_echo:
            # A previous Setting on this connection can still produce an anonymous reply.
            return None
        stamp = self._local_box_time(context.device_id, fields.get("Rdt"))
        if "Rdt" in fields and (stamp is None or stamp.tzinfo != context.wire_dt.tzinfo
                                or stamp < context.wire_dt - _RECEIPT_CLOCK_SKEW):
            return None
        if previous is not None and previous.replayed_targets and not has_wire_echo:
            # Either prior attempt can still produce a receipt with a new date.
            if (not named or (table, key) in previous.replayed_targets
                    or stamp is None or context.injected_wall_dt is None):
                return None
            # DT can precede the send. The same BOX second can still contain an earlier attempt's receipt.
            offset = timedelta(seconds=self._profiles.box_clock_offset(context.device_id))
            receipt_second = (stamp + offset).replace(microsecond=0) - offset
            if receipt_second <= max(previous.stamp, context.wire_dt, context.injected_wall_dt):
                return None
        late = retained is None and context is not self._local_inflight
        replay_fence = previous is not None and (previous.retry_audit_id is not None or previous.replayed_targets)
        if late and (result != "ACK" or stamp is None and not has_wire_echo):
            return None
        # A retained receipt belongs to the event-confirmed write that created this fence.
        if previous is not None and not late and retained is None:
            # A late unbound NACK can belong to either prior attempt on this socket.
            if replay_fence and result == "NACK" and not has_wire_echo:
                return None
            if stamp is None:
                if not has_wire_echo:
                    return None
            elif stamp <= previous.stamp:
                return None
        reply = {"result": result, "reason": fields.get("Reason", "")}
        if stamp is not None:
            reply["rdt"] = fields["Rdt"]
        if has_wire_echo and (context.requires_wire_echo or result == "ACK" and replay_fence):
            reply["wire_echo"] = "true"
        if named:
            reply.update(table=table, todo=key)
        if retained is not None and session_id is not None:
            self._event_receipts.pop(session_id, None)
            reply["event_confirmed"] = "true"
        return reply

    @staticmethod
    def _reply_names_setting(fields: dict[str, str], table: str, key: str) -> bool:
        return fields.get("TblName") == table and (fields.get("ToDo") == key or fields.get("TblItem") == key)

    def _valid_receipt_context(self, context: _LocalInflight | None, session_id: str | None) -> bool:
        return (
            context is not None and context.wire_dt is not None and context.session_id == session_id
            and not context.reply_ambiguous
        )

    def _reply_receipt_context(
        self, session_id: str | None, retained: _LocalInflight | None,
    ) -> _LocalInflight | None:
        context = retained or self._local_receipt_context(session_id)
        if context is None or not self._valid_receipt_context(context, session_id):
            return None
        if retained is not None:
            if time.monotonic() >= self._local_deadline(context):
                return None
        elif session_id in self._generic_reply_quarantine and not context.readback_only:
            return None
        if self.profile_status(context.device_id) != context.profile_status:
            return None
        return context

    def acknowledge(self, table: str, key: str, session_id: str | None = None,
                    *, result: str = "ack", evidence: str = "protocol_ack", reason: str = "",
                    receipt_dt: str | None = None, receipt_echoed: bool = False) -> bool:
        """Acknowledge a bound request with receipt evidence from local_protocol_reply."""
        if result not in {"ack", "nack"}:
            raise ValueError("Acknowledgment result must be ack or nack")
        self._expire_local_inflight()
        context = self._local_receipt_context(session_id)
        if (not self._valid_receipt_context(context, session_id) or context is None
                or (context.request.table, context.request.key) != (table, key)
                or (context.requires_wire_echo and not receipt_echoed)
                or (context.session_id in self._generic_reply_quarantine and not context.readback_only)
                or self.profile_status(context.device_id) != context.profile_status):
            return False
        late = context is not self._local_inflight
        if late and (result != "ack" or not self._cancel_queued_retry(context)):
            return False
        setting = context.request.as_setting()
        retry = (
            result == "nack" and context.online_poll is not None and (table, key) == AC_CHARGE_CONTROL
            and self._retry_current_request(context)
        )
        if result == "nack":
            self._record_audit_step(
                setting, context.device_id, SettingStep.NACK,
                result=SettingResult.PENDING if retry else None, session_id=session_id or "",
            )
        if retry:
            logger.info("BOX rejected %s:%s; waiting to try once on another connection", table, key)
        else:
            self._emit_result(setting, result, source="local", evidence=evidence, reason=reason)
        self._remember_protocol_receipt(context, result, receipt_dt, receipt_echoed, late)
        return True if late else self._finish_local()

    def _protocol_receipt_state(
        self, context: _LocalInflight, receipt_dt: str | None, receipt_echoed: bool, late: bool,
    ) -> tuple[datetime | None, frozenset[tuple[str, str]]]:
        stamp = self._local_box_time(context.device_id, receipt_dt)
        previous = self._online_receipts.get(context.session_id or "")
        replayed_targets = previous.replayed_targets if previous is not None else frozenset()
        if previous is not None and not late and previous.retry_audit_id == context.request.audit_id:
            replayed_targets |= {(context.request.table, context.request.key)}
        if stamp is None and replayed_targets and receipt_echoed:
            stamp = context.wire_dt
        return stamp, replayed_targets

    def _remember_protocol_receipt(
        self, context: _LocalInflight, result: str, receipt_dt: str | None, receipt_echoed: bool, late: bool,
    ) -> None:
        session_id = context.session_id
        if session_id is None:
            return
        stamp, replayed_targets = self._protocol_receipt_state(context, receipt_dt, receipt_echoed, late)
        if context.requires_wire_echo:
            self._generic_reply_quarantine.add(session_id)
            self._remember_readback_slot(context)
            return
        identity = context.request.table, context.request.key
        if (result == "ack" and context.online_poll is not None and stamp is not None
                and stamp.tzinfo is None and context.wire_dt is not None and context.wire_dt.tzinfo is None
                and stamp >= context.wire_dt - _RECEIPT_CLOCK_SKEW):
            self._online_receipts[session_id] = _OnlineReceipt(
                context.online_poll, context.device_id, context.profile_status,
                max(stamp, context.wire_dt) if replayed_targets else stamp, replayed_targets=replayed_targets,
                readback_only=identity == _READBACK_SETTING,
            )
            return
        self._fence_unqualified_protocol_receipt(session_id, context, result)

    def _fence_unqualified_protocol_receipt(self, session_id: str, context: _LocalInflight, result: str) -> None:
        if self._await_timer_change(session_id, context, result):
            return
        self._quarantine_receipt(session_id, context, result)

    def _await_timer_change(self, session_id: str, context: _LocalInflight, result: str) -> bool:
        # A recoverable timer fence owns only the readback-only slot. Never lift
        # the generic quarantine, which can also be held by a conflicting write.
        timer = self._timer_acks.get(context.device_id)
        if (timer is None or timer.context is not context or result != "ack"
                or context.online_poll is None or context.wire_dt is None):
            return False
        self._online_receipts[session_id] = _OnlineReceipt(
            context.online_poll, context.device_id, context.profile_status, context.wire_dt,
            readback_only=True, timer_pending=True,
        )
        return True

    def _quarantine_receipt(self, session_id: str, context: _LocalInflight, result: str) -> None:
        self._generic_reply_quarantine.add(session_id)
        identity = context.request.table, context.request.key
        if identity == _READBACK_SETTING or (result == "ack" and identity not in _TRIGGER_ONLY_SETTINGS):
            self._remember_readback_slot(context)

    def _track_timer_ack(self, device: str, session: str, at: float) -> None:
        """A second identical Tmr is provisional. The normal receipt rules still apply."""
        context = self._local_inflight
        if (context is None or not context.profile_status.plain or context.session_id != session
                or context.device_id != device):
            return
        previous = self._online_receipts.get(session)
        if previous is not None and (previous.retry_audit_id or previous.replayed_targets
                                     or previous.readback_only or previous.timer_pending):
            return
        if (context.injected_at is None or not context.injected_at <= at < self._local_deadline(context)
                or not self._timer_eligible(context)):
            return
        if previous is not None and not context.requires_timer_pair:
            # Even after a dated receipt a timer cannot identify the next command alone.
            context = replace(context, requires_timer_pair=True, early_mode_transition=None)
            self._local_inflight = context
        self._timer_acks[device] = _TimerAck(context, at)

    def _timer_eligible(self, context: _LocalInflight) -> bool:
        device = context.device_id
        return (
            context.online_poll is not None and not context.requires_wire_echo
            and not context.request.retried and not context.reply_ambiguous and not context.event_ambiguous
            and (context.request.table, context.request.key) not in _TRIGGER_ONLY_SETTINGS
            and context.session_id not in self._generic_reply_quarantine
            and context.session_id not in self._event_receipts
            and context.legacy_cloud_generation == self._legacy_cloud_generation
            and context.cloud_revision == self._archive_cloud_revision[device]
            and not self.is_cloud_inflight(device) and self.profile_status(device) == context.profile_status
        )

    def observe_timer_event(
        self, device_id: str, session_id: str, fields: dict[str, str], counter: int | None,
        *, received_at: float | None, allow_local_receipt: bool,
    ) -> None:
        """Promote one local receipt only on a fresh, attributable BOX transition."""
        at = time.monotonic() if received_at is None else received_at
        if allow_local_receipt and is_timer_receipt(fields):
            self._track_timer_ack(device_id, session_id, at)
            return
        timer = self._timer_acks.get(device_id)
        if timer is None or timer.context.session_id != session_id:
            return
        context = timer.context
        if (context.injected_at is None or at - context.injected_at > _CLOUD_OBSERVATION_TIMEOUT_S
                or fields.get("Result") in {"ACK", "NACK"}):
            del self._timer_acks[device_id]
            return
        if counter is None or fields.get("TblName") != "tbl_events":
            return
        self._pair_timer_event(timer, session_id, fields, counter, at, allow_local_receipt)

    def _pair_timer_event(
        self, timer: _TimerAck, session_id: str, fields: dict[str, str], counter: int,
        at: float, allow_local_receipt: bool,
    ) -> None:
        context = timer.context
        kind, content = fields.get("Type", ""), fields.get("Content", "")
        if kind == "Change":
            change = parse_parameter_change(kind, content)
            if change is not None and change[:2] == (context.request.table, context.request.key):
                del self._timer_acks[context.device_id]
            return
        mode = parse_mode_start(kind, content)
        if kind != "Setting" and mode is None:
            return
        del self._timer_acks[context.device_id]
        if (not allow_local_receipt or at < timer.received_at
                or not self._timer_eligible(context) or not self._timer_matches(context, fields, mode)):
            return
        self._confirm_timer_event(context, session_id, fields, counter, mode)

    @staticmethod
    def _timer_matches(context: _LocalInflight, fields: dict[str, str], mode: int | None) -> bool:
        request = context.request
        if (fields.get("ID_Device") != context.device_id or fields.get("ID_SubD", "0") != "0"
                or fields.get("Reason") != "Table" or "Result" in fields or "ver" in fields):
            return False
        if mode is not None:
            return (request.table, request.key) == _MODE_SETTING and same_setting_value(mode, request.value)
        return matches_remote_setting(fields.get("Content", ""), request.table, request.key, str(request.value))

    def _confirm_timer_event(
        self, context: _LocalInflight, session: str, fields: dict[str, str], counter: int, mode: int | None,
    ) -> None:
        request = context.request
        device = context.device_id
        stamp = self._device_time(fields.get("DT"))
        local = self._local_box_time(device, fields.get("DT"))
        if (stamp is None or local is None or context.online_poll is None or context.wire_dt is None
                or not self._timer_time_matches(context, local, counter)):
            return
        base, token = self._event_tokens(device, request.table, request.key, request.value, stamp, counter)
        if base in self._consumed_event_bases or token in self._consumed_event_counters:
            return
        receipt = _OnlineReceipt(
            context.online_poll, device, context.profile_status, max(local, context.wire_dt), timer_confirmed=True,
        )
        if context.requires_timer_pair:
            active = context is self._local_inflight
            if not active and not (self._retry_pending.get(device) is context and self._cancel_queued_retry(context)):
                return
            self._online_receipts[session] = receipt
            self._record_local_event(context, request.value, stamp, counter,
                                     "mode_start" if mode is not None else "setting_event")
            if active:
                self._finish_local()
            return
        previous = self._online_receipts.get(session)
        if previous is not None and previous.timer_pending and previous.poll == context.online_poll:
            # The first ACK already emitted a terminal result. Only upgrade its poll slot.
            self._consume_event(device, request.table, request.key, request.value, stamp, counter)
            self._online_receipts[session] = receipt

    def _timer_time_matches(self, context: _LocalInflight, stamp: datetime, counter: int) -> bool:
        baseline = context.wire_box
        current = self._box_observations.get(context.device_id)
        if (baseline is None or current is None or current.session_id != context.session_id
                or context.wire_dt is None or stamp.tzinfo is not None or current.source_dt.tzinfo is not None
                or current.epoch != baseline.epoch or not self._local_event_epoch_current(context, counter)):
            return False
        return (
            counter > baseline.highwater and counter >= current.highwater
            and stamp > baseline.latest_source_dt and stamp >= current.latest_source_dt
            and context.wire_dt - _RECEIPT_CLOCK_SKEW <= stamp
            and stamp <= czech_local_datetime_from_epoch(int(time.time())) + _RECEIPT_CLOCK_SKEW
        )

    def _local_transition_context(self, session_id: str | None) -> _LocalInflight | None:
        context = self._local_receipt_context(session_id)
        if (context is not None and context.requires_timer_pair
                and (context.request.table, context.request.key) not in _TRIGGER_ONLY_SETTINGS):
            # Only the strict timer path may pair this event with the anonymous reply.
            return None
        return context

    def acknowledge_local_event(self, device_id: str, table: str, key: str,
                                value: Any, source_dt: str | None = None,
                                *, event_id_set: int | None = None,
                                session_id: str | None = None,
                                previous_value: str | None = None,
                                received_at: float | None = None) -> bool:
        """Accept only uniquely attributable, unconsumed value-bearing BOX evidence."""
        self.poll_timeouts()
        context = self._local_transition_context(session_id)
        stamp = self._device_time(source_dt)
        if context is None or stamp is None:
            return False
        owner = self._event_owner(device_id, table, key, value, stamp, event_id_set, session_id, previous_value)
        if (table, key) == _MODE_SETTING and context is not self._local_inflight:
            if context.device_id != device_id:
                return False
            if owner is not None and (owner.source != "local" or owner.request is not context):
                return False
            if owner is not None and received_at is None:
                received_at = time.monotonic()
            return self._acknowledge_late_mode_transition(
                context, value, stamp, event_id_set, previous_value, received_at,
            )
        if owner is None or owner.source != "local" or owner.request is not context:
            if owner is None and (table, key) == _MODE_SETTING:
                self._remember_early_mode_transition(
                    device_id, value, stamp, event_id_set,
                    session_id=session_id, previous_value=previous_value, received_at=received_at,
                )
            return False
        return self._finish_local_event(context, value, stamp, event_id_set)

    def _mode_context_matches(
        self, context: _LocalInflight, value: Any, session_id: str | None, received_at: float,
    ) -> bool:
        return (
            session_id is not None and context.session_id == session_id and not context.event_ambiguous
            and (context.request.table, context.request.key) == _MODE_SETTING
            and not self._cloud_legacy_sessions and context.legacy_cloud_generation == self._legacy_cloud_generation
            and context.injected_at is not None and context.injected_at <= received_at
            and self.profile_status(context.device_id) == context.profile_status
            and same_setting_value(context.request.value, value)
        )

    def _mode_attempt_for_event(
        self, device_id: str, value: Any, event_id_set: int, *,
        session_id: str | None, received_at: float | None,
    ) -> _LocalInflight | None:
        context = self._local_inflight
        if (context is None or context.device_id != device_id or received_at is None
                or received_at >= self._local_deadline(context)
                or not self._mode_context_matches(context, value, session_id, received_at)
                or not self._fresh_local_event(context, event_id_set)):
            return None
        return context

    def _late_mode_time(
        self, context: _LocalInflight, value: Any, stamp: datetime, counter: int | None,
        *, received_at: float | None, allow_shared_counter: bool,
    ) -> datetime | None:
        """Qualify native evidence before the exact timed-out request reaches the wire again."""
        device_id, session_id = context.device_id, context.session_id
        if (self._local_inflight is not None or session_id not in self._used_local_sessions
                or received_at is None or received_at < self._local_deadline(context)
                or not self._mode_context_matches(context, value, session_id, received_at)
                or self._queued_retry(context) is None):
            return None
        baseline, current = context.wire_box, self._box_observations.get(device_id)
        if (baseline is None or current is None or current.session_id != session_id
                or current.epoch != baseline.epoch or counter is None or counter <= baseline.highwater):
            return None
        if counter < current.highwater or (counter == current.highwater and not allow_shared_counter):
            return None
        if not self._local_event_epoch_current(context, counter):
            return None
        local_stamp = self._local_box_time(device_id, stamp.isoformat())
        if (local_stamp is None or local_stamp.tzinfo is not None or current.source_dt.tzinfo is not None
                or local_stamp <= current.latest_source_dt or local_stamp <= baseline.latest_source_dt):
            return None
        base, counter_token = self._event_tokens(device_id, *_MODE_SETTING, value, stamp, counter)
        if base in self._consumed_event_bases or counter_token in self._consumed_event_counters:
            return None
        return local_stamp

    def _acknowledge_late_mode_transition(
        self, context: _LocalInflight, value: Any, stamp: datetime, counter: int | None,
        previous_value: str | None, received_at: float | None,
    ) -> bool:
        if context.wire_dt is None or context.wire_dt.tzinfo is not None:
            return False
        valid_old, old_mode, _ = validate_setting_value(*_MODE_SETTING, previous_value)
        if not valid_old or same_setting_value(old_mode, value):
            return False
        shown = self._late_mode_time(
            context, value, stamp, counter, received_at=received_at, allow_shared_counter=True,
        )
        if shown is None:
            return False
        # The wider historical allowance still requires independent BOX clock samples
        # and a strictly advancing counter. Shared-counter evidence cannot use it.
        if shown < context.wire_dt - _RECEIPT_CLOCK_SKEW and not (
            self._fresh_local_event(context, counter)
            and self._qualified_early_event(context, shown, previous_value, value)
        ):
            return False
        return self._finish_local_event(context, value, stamp, counter)

    def _remember_early_mode_transition(
        self, device_id: str, value: Any, stamp: datetime, event_id_set: int | None, *,
        session_id: str | None, previous_value: str | None, received_at: float | None,
    ) -> None:
        if (event_id_set is None or previous_value is None or not previous_value.strip()
                or same_setting_value(previous_value, value)):
            return
        context = self._mode_attempt_for_event(
            device_id, value, event_id_set, session_id=session_id, received_at=received_at,
        )
        if context is None:
            return
        baseline = context.wire_box
        local_stamp = self._local_box_time(device_id, stamp.isoformat())
        if (baseline is None or baseline.session_id != session_id or baseline.source_dt.tzinfo is not None
                or context.injected_wall_dt is None or context.wire_dt is None
                or local_stamp is None or local_stamp.tzinfo is not None
                or local_stamp <= baseline.source_dt
                or not context.injected_wall_dt - _NATIVE_EVENT_CLOCK_LAG <= local_stamp < context.wire_dt):
            return
        base, _ = self._event_tokens(device_id, *_MODE_SETTING, value, stamp, event_id_set)
        if base not in self._consumed_unqualified_events:
            self._local_inflight = replace(context, early_mode_transition=_EarlyModeTransition(stamp, event_id_set))

    def _review_intervening_mode_frame(
        self, raw: bytes, device_id: str, session_id: str | None, counter: int,
    ) -> None:
        """Invalidate a remembered transition on newer conflicting BOX evidence."""
        context = self._local_inflight
        if context is None or (context.request.table, context.request.key) != _MODE_SETTING:
            context = self._retry_pending.get(device_id)
        if (context is None or context.device_id != device_id or context.session_id != session_id
                or context.wire_box is None or context.wire_dt is None or context.event_ambiguous):
            return
        current = self._box_observations.get(device_id)
        if (current is None or current.session_id != session_id
                or counter < current.highwater or counter <= context.wire_box.highwater):
            return
        fields = native_frame_fields(raw)
        if fields is None:
            return
        stamp = self._local_box_time(device_id, fields.get("DT"))
        if stamp is None or (stamp.tzinfo is None) != (current.source_dt.tzinfo is None):
            return
        if counter == current.highwater and stamp <= current.latest_source_dt:
            return
        value = self._native_mode_value(fields)
        conflicts = value is not None and not same_setting_value(context.request.value, value)
        transition = context.early_mode_transition
        cutoff: datetime | None = context.wire_dt
        if transition is not None:
            cutoff = self._local_box_time(device_id, transition.stamp.isoformat())
        elif fields.get("TblName") == "tbl_events":
            cutoff = context.wire_dt - _RECEIPT_CLOCK_SKEW
        if stamp < current.latest_source_dt or (conflicts and cutoff is not None and stamp >= cutoff):
            invalidated = replace(context, early_mode_transition=None, event_ambiguous=True)
            if context is self._local_inflight:
                self._local_inflight = invalidated
            else:
                self._retry_pending[device_id] = invalidated

    @staticmethod
    def _native_mode_value(fields: dict[str, str]) -> str | int | None:
        """Extract an explicit MODE readback or native transition, if carried by this frame."""
        table, key = _MODE_SETTING
        if fields.get("ID_SubD", "0") != "0":
            return None
        if fields.get("TblName") == table:
            return fields.get(key)
        if fields.get("TblName") == "tbl_events":
            change = parse_parameter_change(fields.get("Type", ""), fields.get("Content", ""))
            if change is not None and change[:2] == _MODE_SETTING:
                return change[2]
        return None

    def acknowledge_local_mode_start(
        self, device_id: str, mode: int, source_dt: str | None, *,
        event_id_set: int, session_id: str | None, received_at: float | None,
    ) -> bool:
        """Use a matching native Factory start as active corroboration or late BOX mode evidence."""
        self.poll_timeouts()
        queued_attempt = self._retry_pending.get(device_id)
        if self._local_inflight is None and queued_attempt is not None:
            if (queued_attempt.session_id != session_id or queued_attempt.injected_wall_dt is None
                    or queued_attempt.requires_timer_pair):
                return False
            stamp = self._device_time(source_dt)
            if stamp is None:
                return False
            shown = self._late_mode_time(
                queued_attempt, mode, stamp, event_id_set,
                received_at=received_at, allow_shared_counter=False,
            )
            if shown is None or shown < queued_attempt.injected_wall_dt:
                return False
            return self._finish_local_event(queued_attempt, mode, stamp, event_id_set, evidence="mode_start")
        context = self._mode_attempt_for_event(
            device_id, mode, event_id_set, session_id=session_id, received_at=received_at,
        )
        if context is None or context.early_mode_transition is None:
            return False
        transition = context.early_mode_transition
        current = self._box_observations.get(device_id)
        started = self._local_box_time(device_id, source_dt)
        if current is None or current.session_id != session_id or current.highwater < transition.counter:
            return False
        if (context.injected_wall_dt is None or started is None or started.tzinfo is not None
                or current.source_dt.tzinfo is not None):
            return False
        if started < max(context.injected_wall_dt, current.latest_source_dt):
            return False
        return self._finish_local_event(context, mode, transition.stamp, transition.counter)

    def _finish_local_event(
        self, context: _LocalInflight, value: Any, stamp: datetime, event_id_set: int | None,
        *, evidence: str = "setting_event",
    ) -> bool:
        late = context is not self._local_inflight
        if late and not self._cancel_queued_retry(context):
            return False
        self._record_local_event(context, value, stamp, event_id_set, evidence)
        self._remember_event_receipt(context)
        return True if late else self._finish_local()

    def _record_local_event(
        self, context: _LocalInflight, value: Any, stamp: datetime, event_id_set: int | None, evidence: str,
    ) -> None:
        request = context.request
        setting = request.as_setting()
        self._consume_event(context.device_id, request.table, request.key, value, stamp, event_id_set)
        self._record_audit_step(setting, context.device_id,
                                SettingStep.ACK_TBL_EVENTS, confirmed_value=value,
                                session_id=context.session_id or "")
        self._emit_result(setting, "ack", source="local", evidence=evidence)

    def _remember_event_receipt(self, context: _LocalInflight) -> None:
        if context.session_id is None:
            return
        self._generic_reply_quarantine.add(context.session_id)
        if context.retain_receipt:
            self._event_receipts[context.session_id] = context
        if (context.request.table, context.request.key) != _RESET_SETTING:
            self._remember_readback_slot(context)

    def _remember_readback_slot(self, context: _LocalInflight) -> None:
        """Let automatic SA follow confirmed writes while ordinary writes stay fenced."""
        if context.session_id is not None and context.online_poll is not None and context.wire_dt is not None:
            self._online_receipts[context.session_id] = _OnlineReceipt(
                context.online_poll, context.device_id, context.profile_status, context.wire_dt, readback_only=True,
            )

    def _clear_global_inflight(self) -> None:
        self._inflight_key = None
        self._inflight_device_id = None
        self._inflight_since = None
        self._local_inflight = None
        self._session_inflight.clear()
        self._expire_waiting()

    def clear_session(self, session_id: str) -> None:
        self._profiles.close_session(session_id)
        self._forget_session_timer(session_id)
        self._cloud_legacy_sessions.discard(session_id)
        self._used_local_sessions.discard(session_id)
        self._online_sa_sessions.discard(session_id)
        self._online_receipts.pop(session_id, None)
        self._terminal_local_timeouts.pop(session_id, None)
        self._generic_reply_quarantine.discard(session_id)
        self._event_receipts.pop(session_id, None)
        context = self._local_inflight
        if context is not None and context.session_id == session_id:
            unsent = context.wire_dt is None
            awaiting_reply = context.injected_at is not None
            self._record_audit_step(context.request.as_setting(), context.device_id,
                                    SettingStep.SESSION_CLEARED,
                                    result=SettingResult.PENDING if unsent or awaiting_reply else None,
                                    session_id=session_id)
            self._session_inflight.pop(session_id, None)
            if unsent:
                self._clear_global_inflight()
            # A sent attempt keeps its original ACK deadline across reconnects.

    def record_injected_box(
        self,
        setting: TwinSetting,
        device_id: str,
        session_id: str = "",
    ) -> None:
        context = self._local_inflight
        if (context is not None and context.wire_dt is not None and context.injected_at is None
                and context.device_id == device_id and context.session_id == (session_id or None)
                and setting == context.request.as_setting()):
            self._bind_injection_time(context)
        self._record_audit_step(
            setting,
            device_id,
            SettingStep.INJECTED_BOX,
            session_id=session_id,
        )

    def _bind_injection_time(self, context: _LocalInflight) -> None:
        offset = self._profiles.box_clock_offset(context.device_id)
        injected_wall_dt = czech_local_datetime_from_epoch(int(time.time() + offset)) - timedelta(seconds=offset)
        self._local_inflight = replace(context, injected_at=time.monotonic(), injected_wall_dt=injected_wall_dt)
        if (context.session_id is not None and context.online_poll is not None
                and (context.request.table, context.request.key) == _READBACK_SETTING):
            self._online_sa_sessions.add(context.session_id)

    def record_ack_box_observed(
        self,
        setting: TwinSetting,
        device_id: str,
        session_id: str = "",
    ) -> None:
        self._record_audit_step(
            setting,
            device_id,
            SettingStep.ACK_BOX_OBSERVED,
            session_id=session_id,
        )

    def record_ack_tbl_events(
        self,
        setting: TwinSetting,
        device_id: str,
        confirmed_value: Any,
        session_id: str = "",
    ) -> None:
        self._record_audit_step(
            setting,
            device_id,
            SettingStep.ACK_TBL_EVENTS,
            confirmed_value=confirmed_value,
            session_id=session_id,
        )

    def record_ack_reason_setting(
        self,
        setting: TwinSetting,
        device_id: str,
        session_id: str = "",
        *,
        terminal: bool = True,
    ) -> None:
        self._record_audit_step(
            setting,
            device_id,
            SettingStep.ACK_REASON_SETTING,
            result=SettingResult.CONFIRMED if terminal else SettingResult.PENDING,
            session_id=session_id,
        )

    def record_nack(
        self,
        setting: TwinSetting,
        device_id: str,
        session_id: str = "",
    ) -> None:
        self._record_audit_step(
            setting,
            device_id,
            SettingStep.NACK,
            session_id=session_id,
        )

    def shutdown(self) -> None:
        context = self._local_inflight
        if context is not None:
            self._record_audit_step(context.request.as_setting(), context.device_id,
                                    SettingStep.SESSION_CLEARED,
                                    session_id=context.session_id or "")
            if context.wire_dt is None:
                self._twin_queue.discard(context.request.source, "shutdown")
            else:
                self._emit_result(context.request.as_setting(), "timeout", source="local",
                                  evidence="no_ack", reason="shutdown")
            self._finish_local()
        for pending in list(self._iter_cloud_pending()):
            self._record_audit_step(pending.setting, pending.device_id, SettingStep.SESSION_CLEARED)
            self._emit_result(pending.setting, "timeout", source="cloud", evidence="no_ack", reason="shutdown")
            self._remove_cloud_pending(pending)
        self._retry_pending.clear()
        self._timer_acks.clear()
        self._twin_queue.clear(reason="shutdown")
        self._event_receipts.clear()

    def control_inflight_snapshot(self) -> str:
        """Read status without expiring requests, emitting callbacks or auditing."""
        cloud = self._oldest_cloud_pending()
        if cloud is not None:
            setting = cloud.setting
            return f"{setting.table}:{setting.key}={setting.value}"
        local = self._local_inflight
        if local is None:
            return ""
        request = local.request
        return f"{request.table}:{request.key}={request.value}"

    def inflight(self) -> tuple[str, str] | None:
        """Preserve the cloud-preferred public compatibility view."""
        pending = self.inflight_setting()
        return (pending[0].table, pending[0].key) if pending is not None else None

    def local_inflight_setting(self, *, session_id: str | None = None) -> tuple[TwinSetting, str] | None:
        """Return an isolated local snapshot, independent of cloud pending/settings replacement."""
        self._expire_local_inflight()
        context = self._local_inflight if session_id is None else self._local_receipt_context(session_id)
        if context is None:
            return None
        return context.request.as_setting(), context.device_id

    def inflight_setting(self) -> tuple[TwinSetting, str] | None:
        """Return the legacy cloud-preferred view without aliasing selected local data."""
        self._expire_cloud_pending()
        pending = self._oldest_cloud_pending()
        if pending is not None:
            return pending.setting, pending.device_id
        return self.local_inflight_setting()

    def has_pending_or_inflight(self, session_id: str | None = None) -> bool:
        """Check if there are pending or inflight settings."""
        self._expire_cloud_pending()
        if session_id is not None:
            if session_id in self._session_inflight:
                return True
        return (bool(self._cloud_legacy_sessions) or bool(self._iter_cloud_pending())
                or self._local_inflight is not None or self.has_pending())

    @staticmethod
    def _wire_counter_matches(text: str, value: int | None) -> bool:
        return text.isascii() and text.isdecimal() and len(text) <= 10 and int(text) == value

    @classmethod
    def _reply_fields_match(cls, fields: dict[str, str], table: str, key: str,
                            counters: _CounterState) -> bool:
        for name, expected in {"TblName": table, "ToDo": key, "TblItem": key}.items():
            if name in fields and fields[name] != expected:
                return False
        return all(name not in fields or cls._wire_counter_matches(fields[name], expected)
                   for name, expected in {"ID": counters.msg_id, "ID_Set": counters.id_set}.items())

    def _observe_cloud_counters(self, fields: dict[str, str], device_id: str,
                                msg_id: int, id_set: int) -> None:
        if (fields.get("ID_Device") == device_id and fields.get("Reason") == "Setting"
                and self._valid_counter(msg_id, _MAX_MSG_ID) and self._valid_counter(id_set, _MAX_ID_SET)
                and self._wire_counter_matches(fields.get("ID", ""), msg_id)
                and self._wire_counter_matches(fields.get("ID_Set", ""), id_set)):
            try:
                self._observe_counters(device_id, msg_id, id_set)
            except ValueError:
                self._profiles.counter_storage_failed(device_id)
                self._refresh_profile_status(device_id)
                logger.warning("Could not preserve Cloud Setting counters for %s", device_id, exc_info=True)

    def begin_cloud_setting(
        self,
        device_id: str,
        table: str,
        key: str,
        value: Any,
        raw_text: str,
        *,
        msg_id: int = 0,
        id_set: int = 0,
        confirm: str = "New",
        session_id: str | None = None,
    ) -> None:
        """Create audit-backed inflight state for a cloud-originated setting."""
        self._expire_cloud_pending()
        self._timer_acks.pop(device_id, None)
        self._cloud_generations[self._cloud_pending_key(device_id, table, key)] += 1

        fields = native_frame_fields(raw_text.encode("utf-8"), allow_repeated_identity=False)
        wire_dt = None
        if (fields is not None and fields.get("ID_Device") == device_id
                and fields.get("Reason") == "Setting" and fields.get("TblName") == table
                and fields.get("TblItem") == key and same_setting_value(value, fields.get("NewValue"))):
            wire_dt = self._device_time(fields.get("DT"))
            self._archive_cloud_revision[device_id] += 1
            self._observe_cloud_counters(fields, device_id, msg_id, id_set)
            queued = self._twin_queue.get(table, key, device_id=device_id)
            if queued is not None and queued.retried:
                self._twin_queue.discard(queued, "superseded_by_cloud")

        incoming_record = make_incoming_record(
            device_id=device_id,
            table=table,
            key=key,
            raw_text=raw_text,
            value=value,
            msg_id=msg_id,
            id_set=id_set,
        )
        if self._telemetry_collector is not None:
            self._telemetry_collector.record_setting_audit_step(incoming_record)

        setting = TwinSetting(
            table=table,
            key=key,
            value=value,
            enqueued_at=time.time(),
            raw_text=incoming_record.raw_text,
            audit_id=incoming_record.audit_id,
            msg_id=msg_id,
            id_set=id_set,
            confirm=confirm,
            device_id=device_id,
        )
        queue_key = self._cloud_pending_key(device_id, table, key)
        self._cloud_pending[queue_key].append(
            _CloudPendingSetting(
                setting=setting,
                device_id=device_id,
                tracked_at=time.monotonic(),
                wire_dt=wire_dt,
                session_id=session_id or None,
            )
        )
        self._quarantine_overlaps(self._cloud_pending[queue_key][-1])
        logger.debug("TwinDelivery: cloud setting tracked as inflight %s:%s", table, key)

    def _cloud_reply_candidates(self, device_id: str, session_id: str,
                                reply_fields: dict[str, str] | None) -> list[_CloudPendingSetting]:
        """Resolve valueless replies only through their exact bound sending session."""
        session = session_id or None
        if (session in self._generic_reply_quarantine or session in self._online_receipts
                or not device_id and session is None):
            return []
        candidates = [pending for pending in self._iter_cloud_pending()
                      if pending.session_id == session and pending.wire_dt is not None
                      and not pending.reason_setting_seen
                      and not pending.reply_ambiguous
                      and (not device_id or pending.device_id == device_id)
                      and (reply_fields is None or self._reply_fields_match(
                          reply_fields, pending.setting.table, pending.setting.key,
                          _CounterState(pending.setting.msg_id, pending.setting.id_set),
                      ))]
        if len(candidates) != 1:
            return []
        return candidates

    def mark_cloud_reason_setting(
        self,
        device_id: str,
        session_id: str = "",
        *,
        reply_fields: dict[str, str] | None = None,
    ) -> tuple[TwinSetting, str] | None:
        self._expire_cloud_pending()
        candidates = self._cloud_reply_candidates(device_id, session_id, reply_fields)
        pending = min(candidates, key=lambda item: item.tracked_at) if candidates else None
        if pending is None:
            return None
        if not pending.reason_setting_seen:
            self.record_ack_reason_setting(
                pending.setting,
                pending.device_id,
                session_id=session_id,
                terminal=False,
            )
            pending.reason_setting_seen = True
            pending.reason_setting_at = time.monotonic()
            self._emit_result(pending.setting, "ack", source="cloud", evidence="protocol_ack")
        return pending.setting, pending.device_id

    def acknowledge_cloud(self, device_id: str, *, session_id: str = "",
                          result: str = "nack", evidence: str = "protocol_nack", reason: str = "",
                          reply_fields: dict[str, str] | None = None) -> bool:
        """Finish only the matching cloud session's oldest request on protocol rejection."""
        if result not in {"ack", "nack"}:
            raise ValueError("Acknowledgment result must be ack or nack")
        self._expire_cloud_pending()
        candidates = self._cloud_reply_candidates(device_id, session_id, reply_fields)
        if not candidates:
            return False
        pending = min(candidates, key=lambda item: item.tracked_at)
        self._emit_result(pending.setting, result, source="cloud", evidence=evidence, reason=reason)
        if result == "nack":
            self.record_nack(pending.setting, pending.device_id, session_id=session_id)
        self._remove_cloud_pending(pending)
        return True

    def match_cloud_tbl_events(
        self,
        device_id: str,
        table: str,
        key: str,
        confirmed_value: Any,
        session_id: str = "",
        source_dt: str | None = None,
        event_id_set: int | None = None,
        *, previous_value: str | None = None,
    ) -> tuple[TwinSetting, str] | None:
        """Retire one uniquely attributable cloud request without double-consuming events."""
        self.poll_timeouts()
        stamp = self._device_time(source_dt)
        if stamp is None:
            return None
        owner = self._event_owner(
            device_id, table, key, confirmed_value, stamp, event_id_set, session_id, previous_value,
        )
        if owner is None or owner.source != "cloud":
            return None
        match = owner.request
        self._consume_event(device_id, table, key, confirmed_value, stamp, event_id_set)
        self.record_ack_tbl_events(
            match.setting, match.device_id, confirmed_value=confirmed_value, session_id=session_id,
        )
        self._emit_result(match.setting, "ack", source="cloud", evidence="setting_event")
        self._remove_cloud_pending(match)
        return match.setting, match.device_id

    def set_cloud_inflight(self, session_id: str | None = None) -> None:
        """Mark the legacy cloud handling flag for a single transport session."""
        self._timer_acks.clear()
        self._legacy_cloud_generation += 1
        self._cloud_legacy_sessions.add(session_id)

    def clear_cloud_inflight(self, session_id: str | None = None) -> None:
        """Clear the matching legacy flag and keep unresolved tracked requests."""
        self._cloud_legacy_sessions.discard(session_id)
        self._expire_cloud_pending()

    def is_cloud_inflight(self, device_id: str | None = None) -> bool:
        """Check whether an applicable Cloud Setting is unresolved."""
        self._expire_cloud_pending()
        return bool(self._cloud_legacy_sessions) or self._oldest_cloud_pending(device_id) is not None

    def has_pending(self, device_id: str | None = None) -> bool:
        """Check whether an applicable local request is waiting."""
        return bool(self._twin_queue.get_pending(device_id=device_id, unsent_only=True))
