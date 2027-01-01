"""Tests for sensor/processor.py — FrameProcessor."""
# pylint: disable=protected-access,missing-function-docstring,too-many-lines
from __future__ import annotations

# pyright: reportMissingImports=false

import json
import logging
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from sensor.processor import FrameProcessor
from sensor.confirmed_store import ConfirmedStateStore
from sensor.loader import SensorMapLoader
from mqtt.client import MQTTClient


# -----------------------------------------------------------------------------
# Fixtures
# -----------------------------------------------------------------------------

@pytest.fixture
def mock_mqtt() -> MagicMock:
    """Create a mock MQTTClient."""
    mqtt = MagicMock(spec=MQTTClient)
    mqtt.send_discovery.return_value = True
    mqtt.publish_state.return_value = True
    return mqtt


@pytest.fixture
def mock_loader() -> MagicMock:
    """Create a mock SensorMapLoader."""
    loader = MagicMock(spec=SensorMapLoader)
    loader.iter_sensors.return_value = []
    return loader


@pytest.fixture
def processor(mock_mqtt: MagicMock, mock_loader: MagicMock) -> FrameProcessor:
    """Create a FrameProcessor with mocked dependencies."""
    return FrameProcessor(mqtt=mock_mqtt, sensor_loader=mock_loader)


@pytest.fixture
def processor_with_proxy(mock_mqtt: MagicMock, mock_loader: MagicMock) -> FrameProcessor:
    return FrameProcessor(
        mqtt=mock_mqtt,
        sensor_loader=mock_loader,
        proxy_device_id="oig_proxy",
    )


# -----------------------------------------------------------------------------
# Basic processing tests
# -----------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_process_empty_data(processor: FrameProcessor, mock_mqtt: MagicMock) -> None:
    """Empty data should not publish anything."""
    await processor.process("DEV01", "tbl_actual", {})
    mock_mqtt.publish_state.assert_not_called()


def test_publish_all_discovery_uses_sensor_map_entries(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    mock_loader.iter_sensors.return_value = [
        ("tbl_actual", "Temp", {"name_cs": "Teplota", "device_mapping": "inverter"}),
        ("tbl_batt", "BAT_V", {"name_cs": "Baterie - Napeti", "device_mapping": "battery"}),
    ]

    processor.publish_all_discovery("DEV01")

    assert mock_mqtt.send_discovery.call_count == 2


def test_publish_all_discovery_skips_isnew_tables(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    mock_loader.iter_sensors.return_value = [
        ("IsNewFW", "BAT_C", {"name_cs": "Stav nabití"}),
        ("IsNewSet", "BAT_C", {"name_cs": "Stav nabití"}),
        ("IsNewWeather", "BAT_C", {"name_cs": "Stav nabití"}),
        ("proxy_control", "PROXY_MODE", {"name_cs": "Proxy - Režim"}),
        ("tbl_actual", "BAT_C", {"name_cs": "Stav nabití"}),
    ]

    processor.publish_all_discovery("DEV01")

    assert mock_mqtt.send_discovery.call_count == 1
    assert mock_mqtt.send_discovery.call_args.kwargs["table"] == "tbl_actual"


def test_publish_all_discovery_skips_batt_prm2_for_single_bank(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    mock_loader.iter_sensors.return_value = [
        ("tbl_batt_prm1", "BAT_CH_HI", {"name_cs": "Baterie - Horní mez nabíjení"}),
        ("tbl_batt_prm2", "BAT_CH_HI", {"name_cs": "Baterie - Horní mez nabíjení"}),
    ]

    processor.publish_all_discovery("DEV01")

    assert mock_mqtt.send_discovery.call_count == 1
    assert mock_mqtt.send_discovery.call_args.kwargs["table"] == "tbl_batt_prm1"


@pytest.mark.asyncio
async def test_restart_replays_direct_box_observations_with_original_ordering(
    tmp_path: Path, mock_mqtt: MagicMock, mock_loader: MagicMock,
) -> None:
    """Restart restores confirmed empty values and ordering without announcing liveness."""
    path = tmp_path / "confirmed.json"
    device = "BOX01"
    stamp = "2026-11-12 14:00:00"
    store = ConfirmedStateStore(path, device)
    assert store.record(
        "tbl_box_prms", {"MODE": 3, "IP": ""}, source_dt=stamp,
        priority=0, origin="direct", baseline=True,
    )
    assert store.record(
        "tbl_invertor_prm1", {"P_MAX_FEED_GRID": 1234}, source_dt=stamp,
        priority=0, origin="actual_mirror",
    )
    restored = FrameProcessor(
        mock_mqtt, mock_loader, state_store=ConfirmedStateStore(path, device),
    )

    mock_mqtt.publish_confirmed_state.return_value = False
    assert restored.replay_confirmed_states() is False
    mock_mqtt.publish_confirmed_state.reset_mock()
    mock_mqtt.publish_confirmed_state.return_value = True
    assert restored.replay_confirmed_states() is True
    mock_mqtt.publish_confirmed_state.assert_called_once_with(
        device, "tbl_box_prms", {"MODE": 3, "IP": ""},
    )
    mock_mqtt.publish_state.assert_not_called()

    await restored.process(
        device, "tbl_box_prms", {"MODE": 0, "_dt": "2026-11-12 13:00:00"},
        confirmed_event=True,
    )
    mock_mqtt.publish_state.assert_not_called()
    assert ConfirmedStateStore(path, device).snapshot()["tables"]["tbl_box_prms"]["fields"]["MODE"]["value"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(("event", "mode"), [("I", 0), ("II", 1), ("III", 2), ("IV", 3), ("IV-UPS", 3)])
async def test_mode_start_updates_and_restores_confirmed_mode(
    tmp_path: Path, mock_mqtt: MagicMock, mock_loader: MagicMock, event: str, mode: int,
) -> None:
    path = tmp_path / "confirmed.json"
    device = "BOX01"
    store = ConfirmedStateStore(path, device)
    processor = FrameProcessor(mock_mqtt, mock_loader, state_store=store)
    await processor.process(device, "tbl_events", {
        "Type": "Factory", "Content": f"HG {event}  Start (Load: 500 W)", "_dt": "2026-11-15 14:00:01",
    })
    mock_mqtt.publish_state.assert_any_call(device, "tbl_box_prms", {"MODE": mode})

    restored = FrameProcessor(mock_mqtt, mock_loader, state_store=ConfirmedStateStore(path, device))
    assert restored.replay_confirmed_states()
    mock_mqtt.publish_confirmed_state.assert_called_once_with(device, "tbl_box_prms", {"MODE": mode})

    conflicting_mode = (mode + 1) % 4
    for stamp in ("2026-11-15 14:00:00", "2026-11-15 14:00:01"):
        await restored.process(device, "tbl_box_prms", {"MODE": conflicting_mode, "IP": "", "_dt": stamp})
        mock_mqtt.publish_state.assert_called_with(device, "tbl_box_prms", {"MODE": mode, "IP": ""})
    await restored.process(device, "tbl_box_prms", {
        "MODE": conflicting_mode, "IP": "", "_dt": "2026-11-15 14:00:02",
    })
    mock_mqtt.publish_state.assert_called_with(device, "tbl_box_prms", {"MODE": conflicting_mode, "IP": ""})


@pytest.mark.asyncio
async def test_non_start_or_undated_events_do_not_publish_mode(
    processor: FrameProcessor, mock_mqtt: MagicMock,
) -> None:
    stamp = "2026-11-15 14:00:01"
    for kind, content, dt in (
        ("Factory", "HG II (Load: 500 W)", stamp),
        ("Factory", "HG IV (Load:748W, PV:0W)", stamp),
        ("Factory", "HG V Start", stamp),
        ("Other", "HG II Start", stamp),
        ("Factory", "HG II Start", "1970-01-01 00:00:00"),
        ("Factory", "HG II Start", None),
    ):
        await processor.process("BOX01", "tbl_events", {"Type": kind, "Content": content, "_dt": dt})
    assert all(call.args[1] == "tbl_events" for call in mock_mqtt.publish_state.call_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_maxfg_export_limit_readback_is_opt_in(
    enabled: bool, tmp_path: Path, mock_mqtt: MagicMock, mock_loader: MagicMock,
) -> None:
    """Only an opted-in processor mirrors valid MAXFG while preserving raw state and siblings."""
    store = ConfirmedStateStore(tmp_path / "confirmed.json", "BOX01")
    options = {"maxfg_as_export_limit_readback": True} if enabled else {}
    processor = FrameProcessor(mock_mqtt, mock_loader, state_store=store, **options)
    await processor.process("BOX01", "tbl_invertor_prm1", {
        "P_MAX_FEED_GRID": 5333, "AAC_MAX_CHRG": 50, "_dt": "2026-11-12 14:00:00",
    })
    mock_mqtt.publish_state.reset_mock()

    await processor.process("BOX01", "tbl_actual", {"MAXFG": 2000.0, "_dt": "2026-11-12 14:01:00"})

    published = [args for args, _kwargs in mock_mqtt.publish_state.call_args_list]
    assert published[0] == ("BOX01", "tbl_actual", {"MAXFG": 2000.0})
    expected = [("BOX01", "tbl_invertor_prm1", {"P_MAX_FEED_GRID": 2000, "AAC_MAX_CHRG": 50})]
    assert published[1:] == (expected if enabled else [])
    field = store.snapshot()["tables"]["tbl_invertor_prm1"]["fields"]["P_MAX_FEED_GRID"]
    assert field["origin"] == ("actual_mirror" if enabled else "direct")
    native = {
        "TblName": "tbl_actual", "Reason": "Table", "ID_Device": "BOX01",
        "DT": "12.11.2026 14:01:00", "MAXFG": "2000.0",
    }
    evidence = {("tbl_invertor_prm1", "P_MAX_FEED_GRID"): "2000"} if enabled else {}
    assert processor.accepted_actual_readbacks("BOX01", native) == evidence
    assert processor.accepted_actual_readbacks("BOX01", native) == evidence
    for key, value in (
        ("ID_Device", "BOX02"), ("ID_SubD", "1"), ("TblName", "IsNewSet"),
        ("Reason", "Setting"), ("DT", "2026-11-12 14:00:00"), ("MAXFG", "2001"),
    ):
        assert not processor.accepted_actual_readbacks("BOX01", {**native, key: value})

    # The previously accepted alias is still stored, but the duplicate did not advance it.
    await processor.process("BOX01", "tbl_actual", {"MAXFG": 2000.0, "_dt": "2026-11-12 14:01:00"})
    assert not processor.accepted_actual_readbacks("BOX01", native)


@pytest.mark.asyncio
async def test_actual_readback_excludes_the_generic_same_name_mirror(
    mock_mqtt: MagicMock, mock_loader: MagicMock,
) -> None:
    mock_loader.iter_sensors.return_value = [("tbl_invertor_prm1", "P_MAX_FEED_GRID", {})]
    processor = FrameProcessor(mock_mqtt, mock_loader, maxfg_as_export_limit_readback=True)
    await processor.process("BOX01", "tbl_invertor_prm1", {
        "P_MAX_FEED_GRID": 5333, "_dt": "2026-11-12 14:00:00",
    })
    await processor.process("BOX01", "tbl_actual", {
        "MAXFG": 2000, "P_MAX_FEED_GRID": 2000, "_dt": "2026-11-12 14:01:00",
    })

    mock_mqtt.publish_state.assert_any_call("BOX01", "tbl_invertor_prm1", {"P_MAX_FEED_GRID": 2000})
    assert not processor.accepted_actual_readbacks("BOX01", {
        "TblName": "tbl_actual", "Reason": "Table", "ID_Device": "BOX01",
        "DT": "2026-11-12 14:01:00", "MAXFG": "2000", "P_MAX_FEED_GRID": "2000",
    })


@pytest.mark.asyncio
async def test_maxfg_needs_a_direct_baseline_for_this_field_and_box(
    tmp_path: Path, mock_mqtt: MagicMock, mock_loader: MagicMock,
) -> None:
    """A sibling, a confirmation event, or a foreign BOX cannot qualify the alias."""
    processor = FrameProcessor(
        mock_mqtt, mock_loader, state_store=ConfirmedStateStore(tmp_path / "state.json", "BOX01"),
        maxfg_as_export_limit_readback=True,
    )
    await processor.process("BOX01", "tbl_invertor_prm1", {
        "AAC_MAX_CHRG": 50, "_dt": "2026-11-12 14:00:00",
    })
    await processor.process("BOX01", "tbl_invertor_prm1", {
        "P_MAX_FEED_GRID": 5333, "_dt": "2026-11-12 14:00:00",
    }, confirmed_event=True)
    await processor.process("BOX02", "tbl_invertor_prm1", {
        "P_MAX_FEED_GRID": 5333, "_dt": "2026-11-12 14:00:00",
    })
    mock_mqtt.publish_state.reset_mock()

    for device in ("BOX01", "BOX02"):
        await processor.process(device, "tbl_actual", {"MAXFG": 2000, "_dt": "2026-11-12 14:01:00"})

    assert [args[:2] for args, _ in mock_mqtt.publish_state.call_args_list] == [
        ("BOX01", "tbl_actual"), ("BOX02", "tbl_actual"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("value", "stamp"),
    [
        (0, "2026-11-12 14:01:00"), (-1, "2026-11-12 14:01:00"),
        (2000.5, "2026-11-12 14:01:00"), (True, "2026-11-12 14:01:00"),
        (float("inf"), "2026-11-12 14:01:00"), (float("nan"), "2026-11-12 14:01:00"),
        (2**32, "2026-11-12 14:01:00"), ("2000", "2026-11-12 14:01:00"),
        (2000, None), (2000, "invalid"), (2000, "2026-11-12T14:01:00Z"),
    ],
)
async def test_maxfg_requires_positive_integer_watts_and_orderable_device_time(
    value: object, stamp: str | None, mock_mqtt: MagicMock, mock_loader: MagicMock,
) -> None:
    processor = FrameProcessor(mock_mqtt, mock_loader, maxfg_as_export_limit_readback=True)
    await processor.process("BOX01", "tbl_invertor_prm1", {
        "P_MAX_FEED_GRID": 5333, "_dt": "2026-11-12 14:00:00",
    })
    mock_mqtt.publish_state.reset_mock()

    await processor.process("BOX01", "tbl_actual", {"MAXFG": value, "_dt": stamp})

    assert [args[:2] for args, _ in mock_mqtt.publish_state.call_args_list] == [("BOX01", "tbl_actual")]


@pytest.mark.asyncio
async def test_maxfg_cannot_replace_a_newer_or_tied_canonical_event(
    tmp_path: Path, mock_mqtt: MagicMock, mock_loader: MagicMock,
) -> None:
    store = ConfirmedStateStore(tmp_path / "state.json", "BOX01")
    processor = FrameProcessor(
        mock_mqtt, mock_loader, state_store=store, maxfg_as_export_limit_readback=True,
    )
    await processor.process("BOX01", "tbl_invertor_prm1", {
        "P_MAX_FEED_GRID": 5333, "_dt": "2026-11-12 14:00:00",
    })
    await processor.process("BOX01", "tbl_invertor_prm1", {
        "P_MAX_FEED_GRID": 3200, "_dt": "2026-11-12 14:03:00",
    }, confirmed_event=True)

    for stamp in ("2026-11-12 14:02:00", "2026-11-12 14:03:00", "2026-11-12 14:04:00"):
        await processor.process("BOX01", "tbl_actual", {"MAXFG": 2000, "_dt": stamp})
    await processor.process("BOX01", "tbl_actual", {"MAXFG": 2500, "_dt": "2026-11-12 14:04:00"})
    await processor.process("BOX01", "tbl_actual", {"BAT_P": -50, "_dt": "2026-11-12 14:05:00"})

    canonical = [args[2]["P_MAX_FEED_GRID"] for args, _ in mock_mqtt.publish_state.call_args_list
                 if args[1] == "tbl_invertor_prm1"]
    assert canonical == [5333, 3200, 2000]
    field = store.snapshot()["tables"]["tbl_invertor_prm1"]["fields"]["P_MAX_FEED_GRID"]
    assert field["sourceDT"] == "2026-11-12 14:04:00"


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent", [False, True])
async def test_maxfg_alias_requires_a_new_baseline_after_firmware_change(
    persistent: bool, tmp_path: Path, mock_mqtt: MagicMock, mock_loader: MagicMock,
) -> None:
    store = ConfirmedStateStore(tmp_path / "state.json", "BOX01") if persistent else None
    processor = FrameProcessor(
        mock_mqtt, mock_loader, state_store=store, maxfg_as_export_limit_readback=True,
    )
    await processor.process("BOX01", "tbl_invertor_prm1", {
        "P_MAX_FEED_GRID": 5333, "SW": "old-fw", "_dt": "2026-11-12 14:00:00",
    })
    await processor.process("BOX01", "tbl_actual", {
        "MAXFG": 2000, "SW": "new-fw", "_dt": "2026-11-12 14:01:00",
    })
    await processor.process("BOX01", "tbl_invertor_prm1", {
        "P_MAX_FEED_GRID": 5000, "SW": "new-fw", "_dt": "2026-11-12 14:02:00",
    })
    await processor.process("BOX01", "tbl_actual", {"MAXFG": 2100, "_dt": "2026-11-12 14:03:00"})

    canonical = [args[2]["P_MAX_FEED_GRID"] for args, _ in mock_mqtt.publish_state.call_args_list
                 if args[1] == "tbl_invertor_prm1"]
    assert canonical == [5333, 5000, 2100]


@pytest.mark.asyncio
async def test_maxfg_restart_replays_history_without_reusing_unproven_baseline(
    tmp_path: Path, mock_mqtt: MagicMock, mock_loader: MagicMock,
) -> None:
    path = tmp_path / "state.json"
    device = "BOX01"
    store = ConfirmedStateStore(path, device)
    assert store.record(
        "tbl_invertor_prm1", {"P_MAX_FEED_GRID": 5333}, source_dt="2026-11-12 14:00:00",
        priority=0, origin="direct", baseline=True,
    )
    processor = FrameProcessor(
        mock_mqtt, mock_loader, state_store=ConfirmedStateStore(path, device),
        maxfg_as_export_limit_readback=True,
    )
    await processor.process(device, "tbl_actual", {"MAXFG": 2000, "_dt": "2026-11-12 14:01:00"})
    mock_mqtt.publish_state.assert_called_with(device, "tbl_invertor_prm1", {"P_MAX_FEED_GRID": 2000})

    restarted = FrameProcessor(
        mock_mqtt, mock_loader, state_store=ConfirmedStateStore(path, device),
        maxfg_as_export_limit_readback=True,
    )
    assert restarted.replay_confirmed_states()
    assert not restarted.accepted_actual_readbacks(device, {
        "TblName": "tbl_actual", "Reason": "Table", "ID_Device": device,
        "DT": "2026-11-12 14:01:00", "MAXFG": "2000",
    })
    mock_mqtt.publish_confirmed_state.assert_any_call(device, "tbl_invertor_prm1", {"P_MAX_FEED_GRID": 2000})
    mock_mqtt.publish_state.reset_mock()

    await restarted.process(device, "tbl_actual", {"MAXFG": 2200, "_dt": "2026-11-12 14:02:00"})

    mock_mqtt.publish_state.assert_called_once_with(device, "tbl_actual", {"MAXFG": 2200})


@pytest.mark.asyncio
async def test_tbl_events_publishes_to_proxy_device(processor_with_proxy: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    mock_loader.lookup.return_value = {
        "name_cs": "Typ udalosti",
        "device_mapping": "proxy",
    }

    await processor_with_proxy.process("DEV01", "tbl_events", {"Type": "Setting"})

    args = mock_mqtt.publish_state.call_args[0]
    assert args[0] == "oig_proxy"
    assert args[1] == "tbl_events"


@pytest.mark.asyncio
async def test_process_skips_internal_keys(processor: FrameProcessor, mock_mqtt: MagicMock) -> None:
    """Keys starting with _ should be skipped."""
    await processor.process("DEV01", "tbl_actual", {"_raw": "data", "_internal": True, "Temp": 25})

    # publish_state should be called with only non-internal keys
    mock_mqtt.publish_state.assert_called_once()
    pub_data = mock_mqtt.publish_state.call_args[0][2]
    assert "_raw" not in pub_data
    assert "_internal" not in pub_data
    assert "Temp" in pub_data


@pytest.mark.asyncio
async def test_process_looks_up_sensor_metadata(processor: FrameProcessor, mock_loader: MagicMock) -> None:
    """Should look up sensor metadata from loader."""
    mock_loader.lookup.return_value = {
        "name_cs": "Teplota",
        "unit_of_measurement": "°C",
        "device_class": "temperature",
        "state_class": "measurement",
        "device_mapping": "inverter",
    }

    await processor.process("DEV01", "tbl_actual", {"Temp": 25.5})

    mock_loader.lookup.assert_called_once_with("tbl_actual", "Temp")


@pytest.mark.asyncio
async def test_process_normalizes_isnew_to_tbl_actual(processor: FrameProcessor, mock_loader: MagicMock) -> None:
    mock_loader.lookup.return_value = {
        "name_cs": "Baterie - Stav nabití",
        "unit_of_measurement": "%",
        "device_mapping": "battery",
    }

    await processor.process("DEV01", "IsNewFW", {"BAT_C": 91})

    mock_loader.lookup.assert_called_once_with("tbl_actual", "BAT_C")


@pytest.mark.asyncio
async def test_process_skips_batt_prm2_when_bat_n_is_single_bank(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    mock_loader.lookup.return_value = {
        "name_cs": "Baterie - Horní mez nabíjení",
        "device_mapping": "battery",
    }

    await processor.process("DEV01", "tbl_batt_prms", {"BAT_N": 1})
    await processor.process("DEV01", "tbl_batt_prm2", {"BAT_CH_HI": 0})

    called_tables = [c[0][1] for c in mock_mqtt.publish_state.call_args_list]
    assert "tbl_batt_prms" in called_tables
    assert "tbl_batt_prm2" not in called_tables


@pytest.mark.asyncio
async def test_process_allows_batt_prm2_when_bat_n_is_two_or_more(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    mock_loader.lookup.return_value = {
        "name_cs": "Baterie - Horní mez nabíjení",
        "device_mapping": "battery",
    }

    await processor.process("DEV01", "tbl_batt_prms", {"BAT_N": 2})
    await processor.process("DEV01", "tbl_batt_prm2", {"BAT_CH_HI": 0})

    called_tables = [c[0][1] for c in mock_mqtt.publish_state.call_args_list]
    assert "tbl_batt_prm2" in called_tables


@pytest.mark.asyncio
async def test_process_skips_batt_prm2_when_values_equal_prm1(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    mock_loader.lookup.return_value = {
        "name_cs": "Baterie - Horní mez nabíjení",
        "device_mapping": "battery",
    }

    await processor.process("DEV01", "tbl_batt_prms", {"BAT_N": 2})
    await processor.process("DEV01", "tbl_batt_prm1", {"BAT_CH_HI": 0, "BAT_DI_HI": 0})
    await processor.process("DEV01", "tbl_batt_prm2", {"BAT_CH_HI": 0, "BAT_DI_HI": 0})

    called_tables = [c[0][1] for c in mock_mqtt.publish_state.call_args_list]
    assert called_tables.count("tbl_batt_prm1") == 1
    assert "tbl_batt_prm2" not in called_tables


@pytest.mark.asyncio
async def test_process_keeps_batt_prm2_when_values_differ_from_prm1(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    mock_loader.lookup.return_value = {
        "name_cs": "Baterie - Horní mez nabíjení",
        "device_mapping": "battery",
    }

    await processor.process("DEV01", "tbl_batt_prms", {"BAT_N": 2})
    await processor.process("DEV01", "tbl_batt_prm1", {"BAT_CH_HI": 0, "BAT_DI_HI": 0})
    await processor.process("DEV01", "tbl_batt_prm2", {"BAT_CH_HI": 10, "BAT_DI_HI": 0})

    prm2_calls = [c for c in mock_mqtt.publish_state.call_args_list if c[0][1] == "tbl_batt_prm2"]
    assert len(prm2_calls) == 1
    assert prm2_calls[0][0][2] == {"BAT_CH_HI": 10}


@pytest.mark.asyncio
async def test_process_sends_discovery_with_metadata(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    """Should send HA discovery with metadata from sensor_map."""
    mock_loader.lookup.return_value = {
        "name_cs": "Teplota",
        "unit_of_measurement": "°C",
        "device_class": "temperature",
        "state_class": "measurement",
        "device_mapping": "inverter",
    }

    await processor.process("DEV01", "tbl_actual", {"Temp": 25.5})

    mock_mqtt.send_discovery.assert_called_once()
    call_kwargs = mock_mqtt.send_discovery.call_args.kwargs
    assert call_kwargs["device_id"] == "DEV01"
    assert call_kwargs["table"] == "tbl_actual"
    assert call_kwargs["sensor_key"] == "Temp"
    assert call_kwargs["sensor_name"] == "Teplota"
    assert call_kwargs["unit"] == "°C"
    assert call_kwargs["device_class"] == "temperature"
    assert call_kwargs["state_class"] == "measurement"
    assert call_kwargs["device_mapping"] == "inverter"


@pytest.mark.asyncio
async def test_process_publishes_state(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    """Should publish state data to MQTT."""
    mock_loader.lookup.return_value = None # No metadata

    await processor.process("DEV01", "tbl_actual", {"Temp": 25.5, "Humid": 60})

    mock_mqtt.publish_state.assert_called_once()
    call_args = mock_mqtt.publish_state.call_args[0]
    assert call_args[0] == "DEV01"
    assert call_args[1] == "tbl_actual"
    pub_data = call_args[2]
    assert pub_data["Temp"] == 25.5
    assert pub_data["Humid"] == 60


@pytest.mark.asyncio
async def test_process_ignores_generic_setting_transport_metadata(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    mock_loader.lookup.return_value = None

    with caplog.at_level(logging.WARNING):
        await processor.process(
            "DEV01",
            "tbl_invertor_prms",
            {
                "ID": 13809469,
                "NewValue": 1,
                "Confirm": "New",
                "TblItem": "MODE",
                "ID_Server": 9,
                "mytimediff": 0,
                "TSec": "2026-03-17 07:03:04",
            },
        )

    mock_mqtt.publish_state.assert_not_called()
    assert "Missing sensor_map entry" not in caplog.text


@pytest.mark.asyncio
async def test_process_ignores_ack_like_transport_metadata(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    mock_loader.lookup.return_value = None

    with caplog.at_level(logging.WARNING):
        await processor.process(
            "DEV01",
            "tbl_actual",
            {
                "Result": "ACK",
                "Rdt": "2025-12-07 20:46:52",
                "Tmr": 100,
            },
        )

    mock_mqtt.publish_state.assert_not_called()
    assert "Missing sensor_map entry" not in caplog.text


@pytest.mark.asyncio
async def test_process_keeps_real_sensor_keys_when_transport_metadata_leaks(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    def lookup(table: str, key: str) -> dict | None:
        if (table, key) == ("tbl_invertor_prms", "MODE"):
            return {"name_cs": "Mode", "device_mapping": "inverter"}
        return None

    mock_loader.lookup.side_effect = lookup

    await processor.process(
        "DEV01",
        "tbl_invertor_prms",
        {
            "MODE": 3,
            "ID": 13809469,
            "NewValue": 3,
            "Confirm": "New",
            "TblItem": "MODE",
            "ID_Server": 9,
            "mytimediff": 0,
            "TSec": "2026-03-17 07:03:04",
        },
    )

    mock_mqtt.publish_state.assert_called_once_with("DEV01", "tbl_invertor_prms", {"MODE": 3})


# -----------------------------------------------------------------------------
# Discovery metadata tests
# -----------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_send_discovery_uses_name_cs_when_available(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    """Should prefer name_cs over name for sensor name."""
    mock_loader.lookup.return_value = {
        "name": "Temperature",
        "name_cs": "Teplota",
        "unit_of_measurement": "°C",
    }

    await processor.process("DEV01", "tbl_actual", {"Temp": 25})

    call_kwargs = mock_mqtt.send_discovery.call_args.kwargs
    assert call_kwargs["sensor_name"] == "Teplota"


@pytest.mark.asyncio
async def test_send_discovery_falls_back_to_name_when_name_cs_missing(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    """Should fall back to name when name_cs is not available."""
    mock_loader.lookup.return_value = {
        "name": "Temperature",
        "unit_of_measurement": "°C",
    }

    await processor.process("DEV01", "tbl_actual", {"Temp": 25})

    call_kwargs = mock_mqtt.send_discovery.call_args.kwargs
    assert call_kwargs["sensor_name"] == "Temperature"


@pytest.mark.asyncio
async def test_send_discovery_falls_back_to_key_when_no_name(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    """Should fall back to key when neither name nor name_cs is available."""
    mock_loader.lookup.return_value = {
        "unit_of_measurement": "°C",
    }

    await processor.process("DEV01", "tbl_actual", {"Temp": 25})

    call_kwargs = mock_mqtt.send_discovery.call_args.kwargs
    assert call_kwargs["sensor_name"] == "Temp"


@pytest.mark.asyncio
async def test_send_discovery_with_binary_sensor(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    """Should handle binary sensor metadata."""
    mock_loader.lookup.return_value = {
        "name_cs": "Nabíjení aktivní",
        "is_binary": True,
        "device_class": "battery_charging",
        "device_mapping": "battery",
    }

    await processor.process("DEV01", "tbl_actual", {"CHARGE": 1})

    call_kwargs = mock_mqtt.send_discovery.call_args.kwargs
    assert call_kwargs["sensor_name"] == "Nabíjení aktivní"
    assert call_kwargs["device_class"] == "battery_charging"
    assert call_kwargs["is_binary"] is True


@pytest.mark.asyncio
async def test_send_discovery_with_entity_category(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    """Should handle entity_category metadata."""
    mock_loader.lookup.return_value = {
        "name_cs": "Stav systému",
        "entity_category": "diagnostic",
        "device_mapping": "inverter",
    }

    await processor.process("DEV01", "tbl_actual", {"Status": "OK"})

    mock_mqtt.send_discovery.assert_called_once()
    call_kwargs = mock_mqtt.send_discovery.call_args.kwargs
    assert call_kwargs["entity_category"] == "diagnostic"


# -----------------------------------------------------------------------------
# Warning decoding tests
# -----------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_process_decodes_warnings_when_warnings_3f_present(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    """Should decode warnings when field has warnings_3f definition."""
    mock_loader.lookup.return_value = {
        "name_cs": "Stav FVE",
        "warnings_3f": [
            {"bit": 8, "key": "ERR_PV", "remark_cs": "Výpadek FV vstupu 1"},
            {"bit": 4, "key": "ERR_PV", "remark_cs": "Výpadek FV vstupu 2"},
        ],
    }

    # Value with bit 8 set (0b100000000 = 256)
    await processor.process("DEV01", "tbl_actual", {"ERR_PV": 256})

    pub_data = mock_mqtt.publish_state.call_args[0][2]
    assert "ERR_PV_warnings" in pub_data
    assert "ERR_PV" in pub_data["ERR_PV_warnings"]
    assert "ERR_PV_warnings_cs" in pub_data
    assert "Výpadek FV vstupu 1" in pub_data["ERR_PV_warnings_cs"]


@pytest.mark.asyncio
async def test_process_decodes_multiple_warnings(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    """Should decode multiple warning bits."""
    mock_loader.lookup.return_value = {
        "name_cs": "Chyby baterie",
        "warnings_3f": [
            {"bit": 4, "key": "ERR_BATT_LOW", "remark_cs": "Baterie nízká"},
            {"bit": 3, "key": "ERR_BATT_UNDER", "remark_cs": "Baterie pod napětím"},
        ],
    }

    # Value with bits 4 and 3 set (1<<4 | 1<<3 = 16 + 8 = 24)
    await processor.process("DEV01", "tbl_actual", {"ERR_BATT": 24})

    pub_data = mock_mqtt.publish_state.call_args[0][2]
    assert "ERR_BATT_warnings" in pub_data
    warnings = pub_data["ERR_BATT_warnings"]
    assert "ERR_BATT_LOW" in warnings
    assert "ERR_BATT_UNDER" in warnings
    assert "ERR_BATT_warnings_cs" in pub_data


@pytest.mark.asyncio
async def test_process_clears_merged_warnings_when_value_is_zero(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    """A zero mask replaces the previous retained alerts, including custom index definitions."""
    mock_loader.lookup.return_value = {
        "name_cs": "Stav FVE",
        "warnings_3f": [
            {"bit": 8, "key": "ERR_PV", "remark_cs": "Přepětí FV vstupu 1", "warning_code": 17},
        ],
    }

    await processor.process("DEV01", "tbl_actual", {"ERR_PV": 256})
    assert mock_mqtt.publish_state.call_args.args[2]["ERR_PV_warning_codes"] == [17]
    await processor.process("DEV01", "tbl_actual", {"ERR_PV": 0})

    pub_data = mock_mqtt.publish_state.call_args[0][2]
    assert pub_data["ERR_PV_warnings"] == []
    assert pub_data["ERR_PV_warnings_cs"] == []
    assert pub_data["ERR_PV_warning_codes"] == []


@pytest.mark.asyncio
async def test_stock_warning_masks_keep_pv_input_state_separate(mock_mqtt, tmp_path):
    map_path = Path(__file__).parents[2] / "addon/oig-proxy/sensor_map.json"
    loader = SensorMapLoader(str(map_path))
    loader.load()
    table = "tbl_invertor_prms"
    store_path = tmp_path / "confirmed.json"
    store = ConfirmedStateStore(store_path, "BOX01")
    # Cache from before this decoder had only the raw numeric fields.
    assert store.record(table, {"ERR_PV": 12, "ERR_GRID": 5}, source_dt=None,
                        priority=0, origin="direct", baseline=True)
    processor = FrameProcessor(mock_mqtt, loader, state_store=store)

    assert processor.replay_confirmed_states()
    replay = mock_mqtt.publish_confirmed_state.call_args.args[2]
    assert replay["ERR_PV"] == 12
    assert replay["ERR_PV_warning_codes"] == []
    assert len(replay["ERR_PV_status_cs"]) == 2
    assert replay["ERR_GRID_warning_codes"] == [2, 4]

    await processor.process("BOX01", table, {"ERR_PV": 14, "ERR_ELSE": 4, "ERR_AC": 13, "ERR_BATT": 16})
    current = mock_mqtt.publish_state.call_args.args[2]
    assert current["ERR_PV"] == 14
    assert current["ERR_PV_warnings_cs"] == ["Příliš vysoké napětí FV1"]
    assert current["ERR_PV_warning_codes"] == [17]
    assert current["ERR_PV_status_cs"] == replay["ERR_PV_status_cs"]
    assert current["ERR_ELSE_warnings_cs"] == ["Přetížení"]
    assert current["ERR_AC_warning_codes"] == [9]
    assert current["ERR_BATT_warning_codes"] == [14]

    await processor.process("BOX01", table, {"ERR_PV": 0, "ERR_GRID": 0, "ERR_ELSE": 0})
    cleared = mock_mqtt.publish_state.call_args.args[2]
    for key in ("ERR_PV", "ERR_GRID", "ERR_ELSE"):
        for suffix in ("warnings", "warnings_cs", "warning_codes", "status_cs"):
            assert cleared[f"{key}_{suffix}"] == []
    assert cleared["ERR_AC_warning_codes"] == [9]
    restarted = FrameProcessor(mock_mqtt, loader, state_store=ConfirmedStateStore(store_path, "BOX01"))
    assert restarted.replay_confirmed_states()
    assert mock_mqtt.publish_confirmed_state.call_args.args[2] == cleared


@pytest.mark.asyncio
async def test_actual_mirror_rebuilds_retained_warning_attributes(mock_mqtt):
    map_path = Path(__file__).parents[2] / "addon/oig-proxy/sensor_map.json"
    loader = SensorMapLoader(str(map_path))
    loader.load()
    processor = FrameProcessor(mock_mqtt, loader)
    table = "tbl_invertor_prms"
    await processor.process("BOX01", table, {"ERR_PV": 2, "ERR_ELSE": 4})
    assert mock_mqtt.publish_state.call_args.args[2]["ERR_ELSE_warning_codes"] == [11]

    await processor.process("BOX01", "tbl_actual", {"ERR_PV": 12, "ERR_ELSE": 0})

    device, table, mirrored = mock_mqtt.publish_state.call_args.args
    assert (device, table) == ("BOX01", "tbl_invertor_prms")
    assert mirrored["ERR_PV"] == 12 and mirrored["ERR_ELSE"] == 0
    assert mirrored["ERR_PV_warnings_cs"] == []
    assert len(mirrored["ERR_PV_status_cs"]) == 2
    assert mirrored["ERR_ELSE_warning_codes"] == []


@pytest.mark.asyncio
async def test_fault_summary_reports_masks_and_preserves_records_on_clear_and_restart(mock_mqtt, tmp_path):
    loader = SensorMapLoader(str(Path(__file__).parents[2] / "addon/oig-proxy/sensor_map.json"))
    loader.load()
    path = tmp_path / "confirmed.json"
    box = "BOX01"
    processor = FrameProcessor(mock_mqtt, loader, state_store=ConfirmedStateStore(path, box))
    event = {"Type": "Warning", "Content": "Power on phase 2 exceeded the limit (5508W) 0x",
             "_dt": "2026-11-21 11:09:44"}
    await processor.process(box, "tbl_events", event)
    await processor.process(box, "tbl_invertor_prm2", {"CODE_ERR": 23})
    await processor.process(box, "tbl_invertor_prms", {"ERR_ELSE": 4, "ERR_PV": 12})
    snapshots = [
        call.args[2] for call in mock_mqtt.publish_confirmed_state.call_args_list
        if call.args[:2] == ("oig_proxy", "fault_summary")
    ]
    assert snapshots, "The diagnostic device did not receive its fault summary"
    active = snapshots[-1]["diagnostics"]
    assert [entry["label"] for entry in active["active_faults"]] == ["Přetížení"]
    assert {entry["kind"] for entry in active["recent_records"]} == {"box_event", "fault_code"}
    assert active["last_code"]["value"] == 23
    await processor.process(box, "tbl_actual", {"ERR_ELSE": 0})
    cleared = mock_mqtt.publish_confirmed_state.call_args.args[2]["diagnostics"]
    assert cleared["active_faults"] == []
    assert any(record["kind"] == "warning_mask" for record in cleared["recent_records"])
    restarted = FrameProcessor(mock_mqtt, loader, state_store=ConfirmedStateStore(path, box))
    mock_mqtt.publish_confirmed_state.reset_mock()
    assert restarted.replay_confirmed_states()
    restored = next(call.args[2]["diagnostics"] for call in mock_mqtt.publish_confirmed_state.call_args_list
                    if call.args[1] == "fault_summary")
    assert restored["recent_records"] == cleared["recent_records"]
    assert restored["active_faults"] == []
    assert not restored["has_live_masks"]


@pytest.mark.asyncio
async def test_fault_summary_waits_for_physical_error_state_and_downgrades_after_outage(mock_mqtt):
    loader = SensorMapLoader(str(Path(__file__).parents[2] / "addon/oig-proxy/sensor_map.json"))
    loader.load()
    processor = FrameProcessor(mock_mqtt, loader)
    await processor.process("BOX01", "tbl_invertor_prms", {"ERR_ELSE": 4}, confirmed_event=True)
    mock_mqtt.publish_confirmed_state.assert_not_called()
    await processor.process("BOX01", "tbl_invertor_prms", {"ERR_ELSE": 4})
    assert mock_mqtt.publish_confirmed_state.call_args.args[2]["diagnostics"]["active_faults"]
    processor.mark_fault_summary_unavailable("BOX01")
    offline = mock_mqtt.publish_confirmed_state.call_args.args[2]["diagnostics"]
    assert offline["active_faults"] == []
    assert not offline["has_live_masks"]
    assert offline["recent_records"][0]["label"] == "Přetížení"


@pytest.mark.asyncio
async def test_fault_summary_keeps_distinct_late_events_without_making_them_active(mock_mqtt):
    loader = SensorMapLoader(str(Path(__file__).parents[2] / "addon/oig-proxy/sensor_map.json"))
    loader.load()
    processor = FrameProcessor(mock_mqtt, loader)
    for stamp, content in (
        ("2026-11-21 11:09:44", "Power on phase 2 exceeded the limit (5508W) 0x"),
        ("2026-11-21 11:08:00", "Earlier warning"),
        ("1970-01-01 00:00:01", "Warning before clock sync"),
    ):
        await processor.process("BOX01", "tbl_events", {"Type": "Warning", "Content": content, "_dt": stamp})
    snapshot = mock_mqtt.publish_confirmed_state.call_args.args[2]["diagnostics"]
    assert snapshot["active_faults"] == []
    assert len(snapshot["recent_records"]) == 3
    assert snapshot["recent_records"][0]["time_basis"] == "proxy"
    assert snapshot["recent_records"][0]["source_at"] == "1970-01-01 00:00:01"


@pytest.mark.asyncio
async def test_process_no_warnings_when_warnings_3f_empty(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    """Should not add warnings field when warnings_3f is empty."""
    mock_loader.lookup.return_value = {
        "name_cs": "Teplota",
        "warnings_3f": [],
    }

    await processor.process("DEV01", "tbl_actual", {"Temp": 25})

    pub_data = mock_mqtt.publish_state.call_args[0][2]
    assert "Temp_warnings" not in pub_data


@pytest.mark.asyncio
async def test_process_no_warnings_when_warnings_3f_missing(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    """Should not add warnings field when warnings_3f is not present."""
    mock_loader.lookup.return_value = {
        "name_cs": "Teplota",
    }

    await processor.process("DEV01", "tbl_actual", {"Temp": 25})

    pub_data = mock_mqtt.publish_state.call_args[0][2]
    assert "Temp_warnings" not in pub_data


# -----------------------------------------------------------------------------
# Edge cases
# -----------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_process_handles_none_metadata(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    """Should handle missing sensor_map entry gracefully."""
    mock_loader.lookup.return_value = None

    await processor.process("DEV01", "tbl_actual", {"UnknownSensor": 42})

    # Should still publish the value even without metadata
    mock_mqtt.publish_state.assert_called_once()
    pub_data = mock_mqtt.publish_state.call_args[0][2]
    assert pub_data["UnknownSensor"] == 42
    mock_mqtt.send_discovery.assert_not_called()


@pytest.mark.asyncio
async def test_process_handles_null_values_in_metadata(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    """Should handle null values in metadata gracefully."""
    mock_loader.lookup.return_value = {
        "name_cs": None,
        "name": "Temperature",
        "unit_of_measurement": None,
        "device_class": None,
        "state_class": None,
    }

    await processor.process("DEV01", "tbl_actual", {"Temp": 25})

    call_kwargs = mock_mqtt.send_discovery.call_args.kwargs
    assert call_kwargs["sensor_name"] == "Temperature"  # Falls back to name
    assert call_kwargs["unit"] == ""  # Empty string for None
    assert call_kwargs["device_class"] == ""  # Empty string for None


@pytest.mark.asyncio
async def test_tbl_actual_mirrors_values_to_core_table(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    mock_loader.iter_sensors.return_value = [
        ("tbl_actual", "FV_P1", {"name_cs": "Aktuální FV1"}),
        ("tbl_dc_in", "FV_P1", {"name_cs": "FVE string 1"}),
    ]

    fresh_processor = FrameProcessor(mqtt=mock_mqtt, sensor_loader=mock_loader)

    def _lookup(table: str, key: str):
        if (table, key) == ("tbl_actual", "FV_P1"):
            return {"name_cs": "Aktuální FV1", "device_mapping": "pv"}
        if (table, key) == ("tbl_dc_in", "FV_P1"):
            return {"name_cs": "FVE string 1", "device_mapping": "pv"}
        return None

    mock_loader.lookup.side_effect = _lookup

    await fresh_processor.process("DEV01", "tbl_actual", {"FV_P1": 321})

    assert mock_mqtt.publish_state.call_count == 2
    first = mock_mqtt.publish_state.call_args_list[0][0]
    second = mock_mqtt.publish_state.call_args_list[1][0]
    assert first[1] == "tbl_actual"
    assert first[2]["FV_P1"] == 321
    assert second[1] == "tbl_dc_in"
    assert second[2]["FV_P1"] == 321


@pytest.mark.asyncio
async def test_process_preserves_original_value_in_pub_data(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    """Should preserve original values in published data."""
    mock_loader.lookup.return_value = {
        "name_cs": "Teplota",
        "unit_of_measurement": "°C",
    }

    await processor.process("DEV01", "tbl_actual", {"Temp": 25.5, "Count": 42})

    pub_data = mock_mqtt.publish_state.call_args[0][2]
    assert pub_data["Temp"] == 25.5
    assert pub_data["Count"] == 42


@pytest.mark.asyncio
async def test_process_with_multiple_sensors(processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock) -> None:
    """Should handle multiple sensors in single frame."""
    def lookup_side_effect(table: str, key: str):
        lookups = {
            "Temp": {"name_cs": "Teplota", "unit_of_measurement": "°C", "device_class": "temperature"},
            "Humid": {"name_cs": "Vlhkost", "unit_of_measurement": "%", "device_class": "humidity"},
            "Pressure": {"name_cs": "Tlak", "unit_of_measurement": "hPa"},
        }
        return lookups.get(key)

    mock_loader.lookup.side_effect = lookup_side_effect

    await processor.process("DEV01", "tbl_actual", {
        "Temp": 25.5,
        "Humid": 60,
        "Pressure": 1013,
    })

    # Should send discovery for each sensor
    assert mock_mqtt.send_discovery.call_count == 3

    # Should publish all values
    pub_data = mock_mqtt.publish_state.call_args[0][2]
    assert pub_data["Temp"] == 25.5
    assert pub_data["Humid"] == 60
    assert pub_data["Pressure"] == 1013


# -----------------------------------------------------------------------------
# Integration-style tests with real loader
# -----------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_integration_with_real_loader_and_temp_sensor(tmp_path) -> None:
    """Integration test with real SensorMapLoader and Temp sensor."""
    # Create a minimal sensor_map.json
    sensor_map = {
        "sensors": {
            "tbl_actual:Temp": {
                "name": "Box Temperature (live)",
                "name_cs": "Střídač - Teplota v boxu (live)",
                "unit_of_measurement": "°C",
                "device_class": "temperature",
                "state_class": "measurement",
                "device_mapping": "inverter",
            }
        }
    }

    map_file = tmp_path / "sensor_map.json"
    map_file.write_text(json.dumps(sensor_map))

    loader = SensorMapLoader(str(map_file))
    loader.load()

    mock_mqtt = MagicMock(spec=MQTTClient)
    mock_mqtt.send_discovery.return_value = True
    mock_mqtt.publish_state.return_value = True

    processor = FrameProcessor(mqtt=mock_mqtt, sensor_loader=loader)

    await processor.process("DEV01", "tbl_actual", {"Temp": 25.5})

    # Verify discovery was sent with correct unit
    call_kwargs = mock_mqtt.send_discovery.call_args.kwargs
    assert call_kwargs["unit"] == "°C"
    assert call_kwargs["device_class"] == "temperature"
    assert call_kwargs["state_class"] == "measurement"

    # Verify state was published
    pub_data = mock_mqtt.publish_state.call_args[0][2]
    assert pub_data["Temp"] == 25.5


# -----------------------------------------------------------------------------
# Timestamp normalization tests
# -----------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_process_normalizes_timestamp_device_class_to_iso(
    processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock
) -> None:
    """Timestamp device_class value should be converted to timezone-aware ISO string."""
    mock_loader.lookup.return_value = {
        "name_cs": "Firmware - Načteno",
        "device_class": "timestamp",
        "device_mapping": "inverter",
    }

    await processor.process("DEV01", "tbl_actual", {"LoadedOn": "2026-03-18 10:07:08"})

    pub_data = mock_mqtt.publish_state.call_args[0][2]
    assert pub_data["LoadedOn"] == "2026-03-18T10:07:08+00:00"


@pytest.mark.asyncio
async def test_process_keeps_non_timestamp_value_unchanged(
    processor: FrameProcessor, mock_mqtt: MagicMock, mock_loader: MagicMock
) -> None:
    """Non-timestamp device_class values should be published unchanged."""
    mock_loader.lookup.return_value = {
        "name_cs": "Teplota",
        "device_class": "temperature",
        "unit_of_measurement": "°C",
        "device_mapping": "inverter",
    }

    await processor.process("DEV01", "tbl_actual", {"Temp": 25.5})

    pub_data = mock_mqtt.publish_state.call_args[0][2]
    assert pub_data["Temp"] == 25.5


@pytest.mark.asyncio
async def test_tbl_actual_partial_frames_merge_with_previous_state(
    mock_mqtt: MagicMock, mock_loader: MagicMock
) -> None:
    mock_loader.iter_sensors.return_value = [
        ("tbl_actual", "LoadedOn", {"name_cs": "Firmware - Načteno"}),
        ("tbl_actual", "Geobaseid", {"name_cs": "Geobáze"}),
        ("tbl_actual", "BAT_C", {"name_cs": "Baterie - Stav nabití"}),
    ]

    def _lookup(table: str, key: str):
        values = {
            ("tbl_actual", "LoadedOn"): {
                "name_cs": "Firmware - Načteno",
                "device_class": "timestamp",
                "device_mapping": "inverter",
            },
            ("tbl_actual", "Geobaseid"): {
                "name_cs": "Geobáze",
                "device_mapping": "inverter",
            },
            ("tbl_actual", "BAT_C"): {
                "name_cs": "Baterie - Stav nabití",
                "unit_of_measurement": "%",
                "device_mapping": "battery",
            },
        }
        return values.get((table, key))

    mock_loader.lookup.side_effect = _lookup
    fresh_processor = FrameProcessor(mqtt=mock_mqtt, sensor_loader=mock_loader)

    await fresh_processor.process(
        "DEV01",
        "tbl_actual",
        {
            "LoadedOn": "2026-03-18 10:07:08",
            "Geobaseid": 15,
            "BAT_C": 91,
        },
    )
    await fresh_processor.process("DEV01", "tbl_actual", {"BAT_C": 92})

    second_payload = mock_mqtt.publish_state.call_args_list[-1][0][2]
    assert second_payload["LoadedOn"] == "2026-03-18T10:07:08+00:00"
    assert second_payload["Geobaseid"] == 15
    assert second_payload["BAT_C"] == 92


@pytest.mark.asyncio
async def test_tbl_actual_mirror_uses_merged_values_on_partial_updates(
    mock_mqtt: MagicMock, mock_loader: MagicMock
) -> None:
    mock_loader.iter_sensors.return_value = [
        ("tbl_actual", "FV_P1", {"name_cs": "Aktuální FV1"}),
        ("tbl_actual", "FV_P2", {"name_cs": "Aktuální FV2"}),
        ("tbl_dc_in", "FV_P1", {"name_cs": "FVE string 1"}),
        ("tbl_dc_in", "FV_P2", {"name_cs": "FVE string 2"}),
    ]

    def _lookup(table: str, key: str):
        values = {
            ("tbl_actual", "FV_P1"): {"name_cs": "Aktuální FV1", "device_mapping": "pv"},
            ("tbl_actual", "FV_P2"): {"name_cs": "Aktuální FV2", "device_mapping": "pv"},
            ("tbl_dc_in", "FV_P1"): {"name_cs": "FVE string 1", "device_mapping": "pv"},
            ("tbl_dc_in", "FV_P2"): {"name_cs": "FVE string 2", "device_mapping": "pv"},
        }
        return values.get((table, key))

    mock_loader.lookup.side_effect = _lookup
    fresh_processor = FrameProcessor(mqtt=mock_mqtt, sensor_loader=mock_loader)

    await fresh_processor.process("DEV01", "tbl_actual", {"FV_P1": 321, "FV_P2": 654})
    await fresh_processor.process("DEV01", "tbl_actual", {"FV_P2": 700})

    mirror_calls = [
        call[0]
        for call in mock_mqtt.publish_state.call_args_list
        if call[0][1] == "tbl_dc_in"
    ]
    assert len(mirror_calls) == 2
    assert mirror_calls[1][2]["FV_P1"] == 321
    assert mirror_calls[1][2]["FV_P2"] == 700


@pytest.mark.asyncio
async def test_process_merges_partial_payload_for_non_actual_table(
    mock_mqtt: MagicMock, mock_loader: MagicMock
) -> None:
    def _lookup(table: str, key: str):
        values = {
            ("tbl_ac_out", "AC_OUT_P"): {"name_cs": "Výstupní výkon", "device_mapping": "load"},
            ("tbl_ac_out", "AC_OUT_V"): {"name_cs": "Výstupní napětí", "device_mapping": "load"},
        }
        return values.get((table, key))

    mock_loader.lookup.side_effect = _lookup
    fresh_processor = FrameProcessor(mqtt=mock_mqtt, sensor_loader=mock_loader)

    await fresh_processor.process("DEV01", "tbl_ac_out", {"AC_OUT_P": 1200, "AC_OUT_V": 230})
    await fresh_processor.process("DEV01", "tbl_ac_out", {"AC_OUT_P": 1250})

    second_payload = mock_mqtt.publish_state.call_args_list[-1][0][2]
    assert second_payload["AC_OUT_P"] == 1250
    assert second_payload["AC_OUT_V"] == 230


@pytest.mark.asyncio
async def test_process_mirror_merge_with_previous_mirror_state(
    mock_mqtt: MagicMock, mock_loader: MagicMock
) -> None:
    mock_loader.iter_sensors.return_value = [
        ("tbl_actual", "LOAD_P", {"name_cs": "Aktuální zátěž"}),
        ("tbl_ac_out", "LOAD_P", {"name_cs": "Zátěž AC výstup"}),
    ]

    def _lookup(table: str, key: str):
        values = {
            ("tbl_actual", "LOAD_P"): {"name_cs": "Aktuální zátěž", "device_mapping": "load"},
            ("tbl_ac_out", "LOAD_P"): {"name_cs": "Zátěž AC výstup", "device_mapping": "load"},
        }
        return values.get((table, key))

    mock_loader.lookup.side_effect = _lookup
    fresh_processor = FrameProcessor(mqtt=mock_mqtt, sensor_loader=mock_loader)
    fresh_processor._last_table_values[("DEV01", "tbl_ac_out")] = {"AC_OUT_V": 230}

    await fresh_processor.process("DEV01", "tbl_actual", {"LOAD_P": 700})

    mirror_calls = [
        call[0]
        for call in mock_mqtt.publish_state.call_args_list
        if call[0][1] == "tbl_ac_out"
    ]
    assert len(mirror_calls) == 1
    assert mirror_calls[0][2]["AC_OUT_V"] == 230
    assert mirror_calls[0][2]["LOAD_P"] == 700
    assert fresh_processor._last_table_values[("DEV01", "tbl_ac_out")] == {
        "AC_OUT_V": 230,
        "LOAD_P": 700,
    }
