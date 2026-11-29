"""Tests for TwinControlHandler.

Tests verify:
- Handler initialization
- MQTT subscription on start
- Message parsing and enqueueing
- Log output verification
- Unsubscribe on stop

Run: PYTHONPATH=addon/oig-proxy pytest tests/v2/test_twin_handler.py -v
"""

# pyright: reportMissingImports=false

# pylint: disable=too-many-public-methods,protected-access,missing-function-docstring,missing-class-docstring

import asyncio
import json
from unittest.mock import MagicMock, call

import pytest

from telemetry.collector import TelemetryCollector
from twin.handler import TwinControlHandler
from twin.state import TwinQueue


PHASE_ENABLED = {"phase_calibration_enabled": True}


class TestTwinControlHandler:
    """Tests for TwinControlHandler class."""

    @pytest.fixture
    def mock_mqtt(self):
        """Create a mock MQTT client."""
        mqtt = MagicMock()
        mqtt.is_ready.return_value = True
        mqtt.subscribe.return_value = True
        mqtt.unsubscribe.return_value = True
        return mqtt

    @pytest.fixture
    def twin_queue(self):
        """Create a fresh TwinQueue instance."""
        return TwinQueue()

    @pytest.fixture
    def handler(self, mock_mqtt, twin_queue):
        """Create a TwinControlHandler instance."""
        return TwinControlHandler(
            mqtt=mock_mqtt,
            twin_queue=twin_queue,
            device_id="test_device_123",
        )

    def test_handler_initialization(self, handler, mock_mqtt, twin_queue):
        """Test handler is initialized with correct attributes."""
        assert handler._mqtt == mock_mqtt
        assert handler._twin_queue == twin_queue
        assert handler._device_id == "test_device_123"
        assert handler._namespace == "oig_local"
        assert handler._topic == "oig/+/control/set"
        assert handler._topic_compat == "oig_local/+/set/#"
        assert handler._subscribed is False

    def test_start_subscribes_to_topic(self, handler, mock_mqtt):
        """Test start() subscribes to the control topic."""
        asyncio.run(handler.start())

        assert mock_mqtt.subscribe.call_count == 2
        mock_mqtt.subscribe.assert_has_calls(
            [
                call("oig/+/control/set", handler._on_message),
                call("oig_local/+/set/#", handler._on_message),
            ]
        )
        assert handler._subscribed is True

    def test_start_when_mqtt_not_ready(self, handler, mock_mqtt):
        """Test start() does nothing when MQTT is not ready."""
        mock_mqtt.is_ready.return_value = False

        asyncio.run(handler.start())

        mock_mqtt.subscribe.assert_not_called()
        assert handler._subscribed is False

    def test_stop_unsubscribes_from_topic(self, handler, mock_mqtt):
        """Test stop() unsubscribes from the control topic."""
        asyncio.run(handler.start())
        assert handler._subscribed is True

        asyncio.run(handler.stop())

        assert mock_mqtt.unsubscribe.call_count == 2
        mock_mqtt.unsubscribe.assert_has_calls(
            [
                call("oig/+/control/set"),
                call("oig_local/+/set/#"),
            ]
        )
        assert handler._subscribed is False

    def test_stop_when_not_subscribed(self, handler, mock_mqtt):
        """Test stop() does nothing when not subscribed."""
        asyncio.run(handler.stop())

        mock_mqtt.unsubscribe.assert_not_called()

    def test_stop_when_mqtt_not_ready(self, handler, mock_mqtt):
        """Test stop() handles MQTT not being ready."""
        asyncio.run(handler.start())
        mock_mqtt.is_ready.return_value = False

        asyncio.run(handler.stop())

        mock_mqtt.unsubscribe.assert_not_called()

    def test_on_message_parses_and_enqueues(self, handler, twin_queue):
        """Test _on_message parses JSON and enqueues setting."""
        payload = json.dumps({"table": "tbl_box_prms", "key": "MODE", "value": 2})

        handler._on_message("oig/test_device_123/control/set", payload.encode("utf-8"))

        assert twin_queue.size() == 1
        setting = twin_queue.get("tbl_box_prms", "MODE")
        assert setting is not None
        assert setting.table == "tbl_box_prms"
        assert setting.key == "MODE"
        assert setting.value == 2

    def test_on_message_with_string_value(self, handler, twin_queue):
        """Test _on_message handles string values."""
        payload = json.dumps({"table": "tbl_box_prms", "key": "MODE", "value": "2"})

        handler._on_message("oig/test_device_123/control/set", payload.encode("utf-8"))

        setting = twin_queue.get("tbl_box_prms", "MODE")
        assert setting.value == 2

    def test_on_message_with_float_value(self, handler, twin_queue):
        """Test _on_message coerces whole-number float to int for integer keys."""
        payload = json.dumps({"table": "tbl_box_prms", "key": "MODE", "value": 2.0})

        handler._on_message("oig/test_device_123/control/set", payload.encode("utf-8"))

        setting = twin_queue.get("tbl_box_prms", "MODE")
        assert setting is not None
        assert setting.value == 2

    def test_on_message_rejects_non_integer_float(self, handler, twin_queue):
        """Non-integer float on an integer-only control key is rejected (no unvalidated write)."""
        payload = json.dumps({"table": "tbl_box_prms", "key": "MODE", "value": 56.5})

        handler._on_message("oig/test_device_123/control/set", payload.encode("utf-8"))

        assert twin_queue.get("tbl_box_prms", "MODE") is None

    def test_on_message_with_boolean_value(self, handler, twin_queue):
        """Test _on_message handles boolean values."""
        payload = json.dumps({"table": "tbl_box_prms", "key": "SA", "value": True})

        handler._on_message("oig/test_device_123/control/set", payload.encode("utf-8"))

        setting = twin_queue.get("tbl_box_prms", "SA")
        assert setting.value == 1

    def test_on_message_missing_table(self, handler, twin_queue, caplog):
        """Test _on_message handles missing table field."""
        payload = json.dumps({"key": "T_Room", "value": 22})

        with caplog.at_level("WARNING"):
            handler._on_message("oig/test_device_123/control/set", payload.encode("utf-8"))

        assert twin_queue.size() == 0
        assert "Invalid message format" in caplog.text

    def test_on_message_missing_key(self, handler, twin_queue, caplog):
        """Test _on_message handles missing key field."""
        payload = json.dumps({"table": "tbl_set", "value": 22})

        with caplog.at_level("WARNING"):
            handler._on_message("oig/test_device_123/control/set", payload.encode("utf-8"))

        assert twin_queue.size() == 0
        assert "Invalid message format" in caplog.text

    def test_on_message_missing_value(self, handler, twin_queue, caplog):
        """Test _on_message handles missing value field."""
        payload = json.dumps({"table": "tbl_set", "key": "T_Room"})

        with caplog.at_level("WARNING"):
            handler._on_message("oig/test_device_123/control/set", payload.encode("utf-8"))

        assert twin_queue.size() == 0
        assert "Invalid message format" in caplog.text

    def test_on_message_invalid_json(self, handler, twin_queue, caplog):
        """Test _on_message handles invalid JSON."""
        payload = b"not valid json"

        with caplog.at_level("WARNING"):
            handler._on_message("oig/test_device_123/control/set", payload)

        assert twin_queue.size() == 0
        assert "Failed to parse JSON" in caplog.text

    def test_on_message_logs_enqueued(self, handler, twin_queue, caplog):
        """Test _on_message logs the enqueued setting."""
        payload = json.dumps({"table": "tbl_box_prms", "key": "MODE", "value": 2})

        with caplog.at_level("INFO"):
            handler._on_message("oig/test_device_123/control/set", payload.encode("utf-8"))

        assert "Twin setting enqueued: tbl_box_prms:MODE=2" in caplog.text

    def test_on_message_overwrites_same_key(self, handler, twin_queue):
        """Test _on_message overwrites existing setting with same key."""
        payload1 = json.dumps({"table": "tbl_box_prms", "key": "MODE", "value": 2})
        payload2 = json.dumps({"table": "tbl_box_prms", "key": "MODE", "value": 1})

        handler._on_message("oig/test_device_123/control/set", payload1.encode("utf-8"))
        handler._on_message("oig/test_device_123/control/set", payload2.encode("utf-8"))

        assert twin_queue.size() == 1
        setting = twin_queue.get("tbl_box_prms", "MODE")
        assert setting.value == 1

    def test_on_message_different_keys(self, handler, twin_queue):
        """Test _on_message handles different keys."""
        payload1 = json.dumps({"table": "tbl_box_prms", "key": "MODE", "value": 2})
        payload2 = json.dumps({"table": "tbl_box_prms", "key": "SA", "value": 1})

        handler._on_message("oig/test_device_123/control/set", payload1.encode("utf-8"))
        handler._on_message("oig/test_device_123/control/set", payload2.encode("utf-8"))

        assert twin_queue.size() == 2

    def test_on_message_different_tables(self, handler, twin_queue):
        """Test _on_message handles different tables."""
        payload1 = json.dumps({"table": "tbl_box_prms", "key": "MODE", "value": 2})
        payload2 = json.dumps({"table": "tbl_batt_prms", "key": "BAT_MIN", "value": 25})

        handler._on_message("oig/test_device_123/control/set", payload1.encode("utf-8"))
        handler._on_message("oig/test_device_123/control/set", payload2.encode("utf-8"))

        assert twin_queue.size() == 2
        assert twin_queue.get("tbl_box_prms", "MODE").value == 2
        assert twin_queue.get("tbl_batt_prms", "BAT_MIN").value == 25


class TestTwinControlHandlerEdgeCases:
    """Edge case tests for TwinControlHandler."""

    @pytest.fixture
    def mock_mqtt(self):
        """Create a mock MQTT client."""
        mqtt = MagicMock()
        mqtt.is_ready.return_value = True
        mqtt.subscribe.return_value = True
        mqtt.unsubscribe.return_value = True
        return mqtt

    @pytest.fixture
    def twin_queue(self):
        """Create a fresh TwinQueue instance."""
        return TwinQueue()

    @pytest.fixture
    def handler(self, mock_mqtt, twin_queue):
        """Create a TwinControlHandler instance."""
        return TwinControlHandler(
            mqtt=mock_mqtt,
            twin_queue=twin_queue,
            device_id="test_device_123",
        )

    def test_on_message_with_null_value(self, handler, twin_queue, caplog):
        """Test _on_message rejects null value as invalid."""
        payload = json.dumps({"table": "tbl_set", "key": "T_Null", "value": None})

        with caplog.at_level("WARNING"):
            handler._on_message("oig/test_device_123/control/set", payload.encode("utf-8"))

        assert twin_queue.size() == 0
        assert "Invalid message format" in caplog.text

    def test_on_message_with_list_value(self, handler, twin_queue):
        payload = json.dumps({"table": "tbl_box_prms", "key": "MODE", "value": [1, 2, 3]})

        handler._on_message("oig/test_device_123/control/set", payload.encode("utf-8"))

        assert twin_queue.size() == 0

    def test_on_message_with_dict_value(self, handler, twin_queue):
        payload = json.dumps({"table": "tbl_box_prms", "key": "MODE", "value": {"a": 1}})

        handler._on_message("oig/test_device_123/control/set", payload.encode("utf-8"))

        assert twin_queue.size() == 0

    def test_on_message_empty_json(self, handler, twin_queue, caplog):
        """Test _on_message handles empty JSON object."""
        payload = json.dumps({})

        with caplog.at_level("WARNING"):
            handler._on_message("oig/test_device_123/control/set", payload.encode("utf-8"))

        assert twin_queue.size() == 0
        assert "Invalid message format" in caplog.text

    def test_on_message_extra_fields(self, handler, twin_queue):
        """Test _on_message ignores extra fields."""
        payload = json.dumps({
            "table": "tbl_box_prms",
            "key": "MODE",
            "value": 2,
            "extra": "ignored",
        })

        handler._on_message("oig/test_device_123/control/set", payload.encode("utf-8"))

        setting = twin_queue.get("tbl_box_prms", "MODE")
        assert setting.value == 2

    def test_on_message_rejects_not_allowed_setting(self, handler, twin_queue, caplog):
        payload = json.dumps({"table": "tbl_box_prms", "key": "NOT_ALLOWED", "value": 1})

        with caplog.at_level("WARNING"):
            handler._on_message("oig/test_device_123/control/set", payload.encode("utf-8"))

        assert twin_queue.size() == 0
        assert "not allowed" in caplog.text

    def test_on_message_rejects_value_below_min(self, handler, twin_queue, caplog):
        payload = json.dumps({"table": "tbl_batt_prms", "key": "BAT_MIN", "value": 10})

        with caplog.at_level("WARNING"):
            handler._on_message("oig/test_device_123/control/set", payload.encode("utf-8"))

        assert twin_queue.size() == 0
        assert "below min" in caplog.text

    @pytest.mark.parametrize(
        "case",
        [
            ("tbl_batt_prms", "BAT_MIN", b"22", {}, 22),
            ("tbl_invertor_prm1", "AAC_MAX_CHRG", b"100", {}, None),
            ("tbl_invertor_prm1", "AAC_MAX_CHRG", b"100", {"grid_export_max_w": 5400}, None),
            ("tbl_invertor_prm1", "AAC_MAX_CHRG", b"0", {"ac_charge_max_a": 125}, 0),
            ("tbl_invertor_prm1", "AAC_MAX_CHRG", b"125", {"ac_charge_max_a": 125}, 125),
            ("tbl_invertor_prm1", "AAC_MAX_CHRG", b"126", {"ac_charge_max_a": 125}, None),
            ("tbl_invertor_prm1", "AAC_MAX_CHRG", b"100", {"ac_charge_max_a": 80}, None),
            ("tbl_invertor_prm1", "AAC_MAX_CHRG", b"100.5", {"ac_charge_max_a": 125}, None),
            ("tbl_invertor_prm1", "P_MAX_FEED_GRID", b"1000", {}, None),
            ("tbl_invertor_prm1", "P_MAX_FEED_GRID", b"1", {"grid_export_max_w": 5400}, 1),
            ("tbl_invertor_prm1", "P_MAX_FEED_GRID", b"5400", {"grid_export_max_w": 5400}, 5400),
            ("tbl_invertor_prm1", "P_MAX_FEED_GRID", b"0", {"grid_export_max_w": 5400}, None),
            ("tbl_invertor_prm1", "P_MAX_FEED_GRID", b"5001", {"grid_export_max_w": 5000}, None),
            ("tbl_invertor_prms", "GRID_PV_OFF", b"1", {"ac_charge_max_a": 125}, None),
            ("tbl_invertor_prms", "GRID_PV_OFF", b"1", {"grid_export_max_w": 5400}, 1),
            ("tbl_invertor_prms", "GRID_PV_ON", b"0", {"grid_export_max_w": 5400}, 0),
            ("tbl_invertor_prms", "TO_GRID", b"1", {"grid_export_max_w": 5400}, 1),
            ("tbl_invertor_prms", "TO_GRID", b"2", {"grid_export_max_w": 5400}, None),
            ("tbl_invertor_prm1", "GRID_PV_ON", b"1", {"grid_export_max_w": 5400}, None),
            pytest.param(("tbl_invertor_prm1", "P_CAL_R", b"90", {}, None), id="phase-disabled"),
            pytest.param(("tbl_invertor_prm1", "P_CAL_R", b"0", PHASE_ENABLED, 0), id="phase-r-zero"),
            pytest.param(("tbl_invertor_prm1", "P_CAL_R", b"50", PHASE_ENABLED, 50), id="phase-r-fifty"),
            pytest.param(("tbl_invertor_prm1", "P_CAL_R", b"75", PHASE_ENABLED, 75), id="phase-r-seventy-five"),
            pytest.param(("tbl_invertor_prm1", "P_CAL_R", b"90.0", PHASE_ENABLED, 90), id="phase-r-normalized"),
            pytest.param(("tbl_invertor_prm1", "P_CAL_S", b"90", PHASE_ENABLED, 90), id="phase-s-ninety"),
            pytest.param(("tbl_invertor_prm1", "P_CAL_T", b"90", PHASE_ENABLED, 90), id="phase-t-ninety"),
            pytest.param(("tbl_invertor_prm1", "P_CAL_R", b"99", PHASE_ENABLED, 99), id="phase-r-above-ninety"),
            pytest.param(("tbl_invertor_prm1", "P_CAL_S", b"75", PHASE_ENABLED, 75), id="phase-s-restore"),
            pytest.param(("tbl_invertor_prm1", "P_CAL_T", b"75", PHASE_ENABLED, 75), id="phase-t-restore"),
            pytest.param(("tbl_invertor_prm1", "P_CAL_R", b"89.5", PHASE_ENABLED, None), id="phase-fraction"),
            pytest.param(("tbl_invertor_prm1", "P_CAL_R", b"NaN", PHASE_ENABLED, None), id="phase-nonfinite"),
            pytest.param(("tbl_invertor_prm1", "P_CAL_R", b"off", PHASE_ENABLED, None), id="phase-boolean"),
            pytest.param(("tbl_invertor_prms", "P_CAL_R", b"90", PHASE_ENABLED, None), id="phase-wrong-table"),
        ],
    )
    def test_on_message_accepts_compat_topic_value_with_validation(self, mock_mqtt, twin_queue, case):
        table, key, payload, limit_options, expected = case
        device_id = "test_device_123"
        options = {}
        if limit_options:
            from settings_constraints import PowerControlLimits

            options["power_limits"] = PowerControlLimits(**limit_options)
        handler = TwinControlHandler(mock_mqtt, twin_queue, device_id, require_profile=True, **options)
        twin_queue.set_profile_epoch(7, device_id=device_id)

        handler._on_message(f"oig_local/{device_id}/set/{table}/{key}", payload)

        setting = twin_queue.get(table, key, device_id=device_id)
        if expected is None:
            assert setting is None
            assert twin_queue.size() == 0
        else:
            assert setting is not None
            assert isinstance(setting.value, int) and not isinstance(setting.value, bool)
            assert setting.value == expected
            assert setting.profile_epoch == 7

    @pytest.mark.parametrize(
        ("payload", "expected"),
        [
            (b"true", 1),
            (b"ON", 1),
            (b"false", 0),
            (b"off", 0),
        ],
    )
    def test_on_message_accepts_compat_switch_payloads(self, handler, twin_queue, payload, expected):
        handler._on_message(
            "oig_local/test_device_123/set/tbl_box_prms/SA",
            payload,
        )

        setting = twin_queue.get("tbl_box_prms", "SA")
        assert setting is not None
        assert setting.value == expected

    def test_on_message_routes_proxy_control_without_queue(self, mock_mqtt, twin_queue):
        called = []

        def _cb(table, key, value):
            called.append((table, key, value))
            return True

        handler = TwinControlHandler(
            mqtt=mock_mqtt,
            twin_queue=twin_queue,
            device_id="test_device_123",
            proxy_control_handler=_cb,
        )

        payload = json.dumps({"table": "proxy_control", "key": "PROXY_MODE", "value": 2})
        handler._on_message("oig/test_device_123/control/set", payload.encode("utf-8"))

        assert called == [("proxy_control", "PROXY_MODE", 2)]
        assert twin_queue.size() == 0

    def test_start_uses_custom_namespace_for_compat_topic(self, mock_mqtt, twin_queue):
        handler = TwinControlHandler(
            mqtt=mock_mqtt,
            twin_queue=twin_queue,
            device_id="test_device_123",
            namespace="custom_ns",
        )

        asyncio.run(handler.start())

        mock_mqtt.subscribe.assert_has_calls(
            [
                call("oig/+/control/set", handler._on_message),
                call("custom_ns/+/set/#", handler._on_message),
            ]
        )

    def test_on_message_accepts_custom_namespace_compat_topic(self, mock_mqtt, twin_queue):
        handler = TwinControlHandler(
            mqtt=mock_mqtt,
            twin_queue=twin_queue,
            device_id="test_device_123",
            namespace="custom_ns",
        )

        handler._on_message(
            "custom_ns/test_device_123/set/tbl_batt_prms/BAT_MIN",
            b"22",
        )

        setting = twin_queue.get("tbl_batt_prms", "BAT_MIN")
        assert setting is not None
        assert setting.value == 22

    def test_handler_with_different_device_id(self, mock_mqtt, twin_queue):
        """Test handler uses correct topic for different device ID."""
        handler = TwinControlHandler(
            mqtt=mock_mqtt,
            twin_queue=twin_queue,
            device_id="my_device_456",
        )

        assert handler._topic == "oig/+/control/set"

    def test_start_logs_subscription(self, handler, mock_mqtt, caplog):
        """Test start() logs subscription message."""
        with caplog.at_level("INFO"):
            asyncio.run(handler.start())

        assert "Subscribed to oig/+/control/set" in caplog.text

    def test_stop_logs_unsubscription(self, handler, mock_mqtt, caplog):
        """Test stop() logs unsubscription message."""
        asyncio.run(handler.start())

        with caplog.at_level("INFO"):
            asyncio.run(handler.stop())

        assert "Unsubscribed from oig/+/control/set" in caplog.text


class TestTwinControlHandlerSettingsAudit:
    @pytest.fixture
    def mock_mqtt(self):
        mqtt = MagicMock()
        mqtt.is_ready.return_value = True
        return mqtt

    @pytest.fixture
    def twin_queue(self):
        return TwinQueue()

    @pytest.fixture
    def telemetry_collector(self):
        return TelemetryCollector(interval_s=300)

    @pytest.fixture
    def handler(self, mock_mqtt, twin_queue, telemetry_collector):
        return TwinControlHandler(
            mqtt=mock_mqtt,
            twin_queue=twin_queue,
            device_id="test_device_123",
            telemetry_collector=telemetry_collector,
        )

    def test_accepted_setting_audit_records_incoming_and_enqueued_steps(
        self,
        handler,
        telemetry_collector,
        twin_queue,
    ):
        payload = json.dumps({"table": "tbl_box_prms", "key": "MODE", "value": 2})

        handler._on_message("oig/test_device_123/control/set", payload.encode("utf-8"))

        assert twin_queue.size() == 1
        assert len(telemetry_collector.settings_audit) == 2

        incoming, enqueued = telemetry_collector.settings_audit
        assert incoming["step"] == "incoming"
        assert incoming["result"] == "pending"
        assert incoming["raw_text"] == payload
        assert incoming["audit_id"].startswith("aud_")

        assert enqueued["step"] == "enqueued"
        assert enqueued["result"] == "pending"
        assert enqueued["raw_text"] == payload
        assert enqueued["audit_id"] == incoming["audit_id"]

        setting = twin_queue.get("tbl_box_prms", "MODE")
        assert setting is not None
        assert setting.audit_id == incoming["audit_id"]
        assert getattr(setting, "raw_text", "") == payload

    def test_rejected_setting_audit_still_emits_diagnostics(
        self,
        handler,
        telemetry_collector,
        twin_queue,
    ):
        handler._on_message(
            "oig_local/test_device_123/set/tbl_batt_prms/BAT_MIN",
            b"10",
        )

        assert twin_queue.size() == 0
        assert len(telemetry_collector.settings_audit) == 2

        incoming, rejected = telemetry_collector.settings_audit
        assert incoming["step"] == "incoming"
        assert incoming["raw_text"] == "10"
        assert rejected["step"] == "rejected_validation"
        assert rejected["result"] == "rejected"
        assert rejected["raw_text"] == "10"
        assert rejected["audit_id"] == incoming["audit_id"]
        assert telemetry_collector.setting_burst_current_active is True
        assert telemetry_collector.setting_burst_next_windows_remaining == 1

    def test_adjacent_duplicate_keeps_original_request_and_audit(
        self, handler, telemetry_collector, twin_queue,
    ):
        original = handler.admit_message(
            "oig/test_device_123/control/set",
            b'{"table": "tbl_box_prms", "key": "MODE", "value": 2}',
        )
        assert original is not None
        enqueued_at = original.enqueued_at

        duplicate = handler.admit_message("oig_local/test_device_123/set/tbl_box_prms/MODE", b"2")

        assert duplicate is original
        assert twin_queue.get("tbl_box_prms", "MODE") is original
        assert original.enqueued_at == enqueued_at
        assert [record["step"] for record in telemetry_collector.settings_audit] == ["incoming", "enqueued"]
        assert all(record["audit_id"] == original.audit_id for record in telemetry_collector.settings_audit)

    def test_automatic_refresh_rejects_an_existing_manual_refresh(
        self, handler, telemetry_collector, twin_queue, caplog,
    ):
        topic = "oig_local/test_device_123/set/tbl_box_prms/SA"
        manual_refresh = handler.admit_message(topic, b"1")
        assert manual_refresh is not None

        assert handler.admit_message(topic, b"1", only_if_empty=True) is None
        assert twin_queue.get("tbl_box_prms", "SA") is manual_refresh
        assert "a command is queued" in caplog.text
        assert "ver profile unavailable" not in caplog.text
        assert [record["step"] for record in telemetry_collector.settings_audit] == [
            "incoming", "enqueued", "incoming", "rejected_validation",
        ]

    def test_replacement_does_not_supersede_a_request_already_sent(
        self, handler, telemetry_collector, twin_queue, monkeypatch,
    ):
        topic = "oig_local/test_device_123/set/tbl_box_prms/MODE"
        original = handler.admit_message(topic, b"2")
        assert original is not None and twin_queue.mark_sent(original)
        admit = twin_queue.admit

        def admit_while_delivery_completes(*args, **kwargs):
            result = admit(*args, **kwargs)
            twin_queue.release_sent(original)
            return result

        monkeypatch.setattr(twin_queue, "admit", admit_while_delivery_completes)

        replacement = handler.admit_message(topic, b"1")

        assert replacement is not None and replacement is not original
        assert [record["step"] for record in telemetry_collector.settings_audit] == [
            "incoming", "enqueued", "incoming", "enqueued",
        ]

    def test_overwrite_same_key_audit_emits_superseded_before_replacement_enqueue(
        self,
        handler,
        telemetry_collector,
        twin_queue,
    ):
        payload1 = json.dumps({"table": "tbl_box_prms", "key": "MODE", "value": 2})
        payload2 = json.dumps({"table": "tbl_box_prms", "key": "MODE", "value": 1})

        handler._on_message("oig/test_device_123/control/set", payload1.encode("utf-8"))
        first_audit_id = telemetry_collector.settings_audit[-1]["audit_id"]

        handler._on_message("oig/test_device_123/control/set", payload2.encode("utf-8"))

        assert twin_queue.size() == 1
        steps = [record["step"] for record in telemetry_collector.settings_audit]
        assert steps == ["incoming", "enqueued", "incoming", "superseded", "enqueued"]

        replacement_enqueued = telemetry_collector.settings_audit[-1]
        replacement_incoming = telemetry_collector.settings_audit[-3]
        superseded = telemetry_collector.settings_audit[-2]

        assert superseded["audit_id"] == first_audit_id
        assert superseded["result"] == "superseded"
        assert superseded["raw_text"] == payload1
        assert replacement_incoming["audit_id"] != first_audit_id
        assert replacement_enqueued["audit_id"] == replacement_incoming["audit_id"]
        assert replacement_enqueued["raw_text"] == payload2

        setting = twin_queue.get("tbl_box_prms", "MODE")
        assert setting is not None
        assert setting.value == 1
        assert setting.audit_id == replacement_enqueued["audit_id"]
        assert getattr(setting, "raw_text", "") == payload2


@pytest.mark.parametrize("control", ["mode", "ac_charge", "phase_correction"])
def test_device_profile_is_required_before_command_admission(control, caplog):
    queue = TwinQueue()
    options = {}
    if control != "mode":
        from settings_constraints import PowerControlLimits

        table = "tbl_invertor_prm1"
        if control == "phase_correction":
            options["power_limits"] = PowerControlLimits(**PHASE_ENABLED)
            key, value = "P_CAL_R", 90
        else:
            options["power_limits"] = PowerControlLimits(ac_charge_max_a=125)
            key, value = "AAC_MAX_CHRG", 100
    else:
        table, key, value = "tbl_box_prms", "MODE", 1
    handler = TwinControlHandler(MagicMock(), queue, "10001", require_profile=True, **options)
    topic = "oig/10001/control/set"
    request = json.dumps({"table": table, "key": key, "value": value}).encode()
    queue.set_profile_epoch(9, device_id="20002")

    handler._on_message(topic, request)
    assert queue.size() == 0
    assert "ver profile unavailable" in caplog.text
    assert "command is queued" not in caplog.text

    queue.set_profile_epoch(10, device_id="10001")
    handler._on_message(topic, request)
    setting = queue.get(table, key, device_id="10001")
    assert setting is not None
    assert setting.profile_epoch == 10
