"""Optional native Home Assistant dashboard for publisher-derived help."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from jinja2 import Environment
import pytest
import yaml

from mqtt.client import MQTTClient
from mqtt.status import ProxyStatusPublisher
from protocol.frame import build_frame
from protocol.frames import build_setting_frame
from protocol.ver_profile import VerProfile, native_frame_fields
from sensor.loader import SensorMapLoader
from sensor.processor import FrameProcessor
from twin.delivery import TwinDelivery
from twin.state import TwinQueue


FIXTURES = Path(__file__).parent / "fixtures" / "ha_catalog_help"
ADDON = Path(__file__).resolve().parents[2] / "addon" / "oig-proxy"
MAP_PATH = ADDON / "sensor_map.json"


class Broker:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str, int, bool]] = []

    def publish(self, topic: str, payload: str, *, qos: int, retain: bool):
        self.messages.append((topic, payload, qos, retain))
        return SimpleNamespace(rc=0)


def _published_json(broker: Broker, predicate) -> list[dict]:
    published: list[dict] = []
    for topic, payload, *_ in broker.messages:
        try:
            decoded = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if predicate(topic, decoded):
            published.append(decoded)
    return published


def _make_publisher():
    mqtt = MQTTClient(host="unused.invalid", port=1883, namespace="oig_local")
    broker = Broker()
    mqtt._client = broker
    mqtt.connected = True
    loader = SensorMapLoader(str(MAP_PATH))
    loader.load()
    status = ProxyStatusPublisher(
        mqtt, 60, "oig_proxy", sensor_loader=loader, get_configured_mode=lambda: "online",
    )
    processor = FrameProcessor(mqtt, loader, proxy_device_id="oig_proxy")
    return mqtt, broker, loader, status, processor


def _run_recorded_exchange(exchange: dict, status: ProxyStatusPublisher) -> None:
    outcomes: list[dict] = []
    delivery = TwinDelivery(TwinQueue(), None, on_result=outcomes.append)
    timestamp = 1_790_000_000
    request = build_setting_frame(
        device_id="12345",
        table=exchange["table"],
        key=exchange["key"],
        value=exchange["requested"],
        id_set=timestamp,
        msg_id=13_800_001,
        profile=VerProfile(39, 0x1940),
    ).decode()
    fields = native_frame_fields(request.encode())
    assert fields is not None
    delivery.begin_cloud_setting(
        device_id=fields["ID_Device"],
        table=fields["TblName"],
        key=fields["TblItem"],
        value=exchange["requested"],
        raw_text=request,
        msg_id=int(fields["ID"]),
        id_set=int(fields["ID_Set"]),
        session_id=exchange["label"],
    )
    response = build_frame(f"<Result>{exchange['response']}</Result><Reason>Setting</Reason>").encode()
    response_fields = native_frame_fields(response)
    assert response_fields is not None
    assert delivery.acknowledge_cloud(
        fields["ID_Device"],
        session_id=exchange["label"],
        result=response_fields["Result"].lower(),
        evidence="protocol_ack" if exchange["response"] == "ACK" else "protocol_nack",
        reason=exchange["reason"],
    )
    assert len(outcomes) == 1
    status.record_setting_result(outcomes[0])


def _render_card(card: dict, configs: list[dict], broker: Broker, loader: SensorMapLoader, exchange: dict) -> str:
    result_metadata = next(
        metadata for _table, _key, metadata in loader.iter_sensors()
        if metadata.get("name_cs") == "Control - poslední výsledek"
    )
    mode_metadata = next(
        metadata for _table, _key, metadata in loader.iter_sensors()
        if metadata.get("name_cs") == "Režim"
    )
    result_config = next(item for item in configs if item.get("name") == result_metadata["name_cs"])
    mode_config = next(item for item in configs if item.get("name") == mode_metadata["name_cs"])
    content = card["content"].replace("__RESULT_ENTITY__", result_config["default_entity_id"])
    content = content.replace("__MODE_ENTITY__", mode_config["default_entity_id"])

    def published_payload(config: dict) -> dict:
        payloads = [
            json.loads(payload) for topic, payload, *_ in broker.messages
            if topic == config["state_topic"]
        ]
        return payloads[-1]

    result_payload = published_payload(result_config)
    mode_payload = published_payload(mode_config)
    attributes_template = result_config["json_attributes_template"]
    attributes = json.loads(Environment().from_string(attributes_template).render(value_json=result_payload))
    result_state = Environment().from_string(result_config["value_template"]).render(value_json=result_payload)
    mode_state = Environment().from_string(mode_config["value_template"]).render(value_json=mode_payload)
    states = {
        result_config["default_entity_id"]: result_state,
        mode_config["default_entity_id"]: mode_state,
    }
    return Environment().from_string(content).render(
        state_attr=lambda entity, key: attributes.get(key) if entity == result_config["default_entity_id"] else None,
        states=lambda entity: states.get(entity, "unknown"),
    )


@pytest.mark.parametrize("label", ["accepted", "rejected"])
def test_native_dashboard_displays_help_state_intent_status_without_controlling_validation(label):
    exchanges = json.loads((FIXTURES / "recorded_mode_exchanges.json").read_text(encoding="utf-8"))
    exchange = next(item for item in exchanges if item["label"] == label)
    mqtt, broker, loader, status, processor = _make_publisher()

    status._publish()
    processor.publish_all_discovery("12345")
    mqtt.publish_state("12345", exchange["table"], {exchange["key"]: exchange["confirmed"]})
    _run_recorded_exchange(exchange, status)

    configs = _published_json(broker, lambda topic, _payload: topic.startswith("homeassistant/"))
    card = yaml.safe_load((FIXTURES / "dashboard.yaml").read_text(encoding="utf-8"))
    rendered = _render_card(card, configs, broker, loader, exchange)

    assert "Požadovaný režim Boxu:" in rendered
    assert "Potvrzený režim Boxu:" in rendered
    assert not any("/set/" in topic for topic, *_ in broker.messages)
    if label == "rejected":
        requested = str(exchange["requested"])
        mode_metadata = loader.lookup(exchange["table"], exchange["key"])
        assert mode_metadata is not None
        enum_map = mode_metadata.get("enum_map", {})
        confirmed = enum_map.get(str(exchange["confirmed"]), str(exchange["confirmed"]))
        assert requested != confirmed
        assert requested in rendered
        assert confirmed in rendered
        assert exchange["reason"] in rendered
        assert "nack" in rendered.lower()
    else:
        assert str(exchange["requested"]) in rendered
        assert str(exchange["confirmed"]) in rendered
        assert "ack" in rendered.lower()


def test_native_dashboard_does_not_label_an_unrelated_last_result_as_mode():
    exchanges = json.loads((FIXTURES / "recorded_mode_exchanges.json").read_text(encoding="utf-8"))
    exchange = next(item for item in exchanges if item["label"] == "other-mode-key")
    mqtt, broker, loader, status, processor = _make_publisher()

    status._publish()
    processor.publish_all_discovery("12345")
    mqtt.publish_state("12345", "tbl_box_prms", {exchange["key"]: 0})
    _run_recorded_exchange(exchange, status)

    configs = _published_json(broker, lambda topic, _payload: topic.startswith("homeassistant/"))
    card = yaml.safe_load((FIXTURES / "dashboard.yaml").read_text(encoding="utf-8"))
    rendered = _render_card(card, configs, broker, loader, exchange)

    assert "Poslední výsledek se netýká požadavku na režim Boxu." in rendered
    assert "Požadovaný režim Boxu:" not in rendered


def test_native_component_schemas_help_links_unknown_codes_and_stable_attributes():
    mqtt, broker, loader, status, processor = _make_publisher()
    status._publish()
    processor.publish_all_discovery("12345")
    configs = _published_json(broker, lambda topic, _payload: topic.startswith("homeassistant/"))
    assert configs
    assert not any("description" in config for config in configs)

    result_metadata = next(
        metadata for _table, _key, metadata in loader.iter_sensors()
        if metadata.get("name_cs") == "Control - poslední výsledek"
    )
    result_config = next(config for config in configs if config.get("name") == result_metadata["name_cs"])
    payload = next(
        json.loads(value) for topic, value, *_ in broker.messages
        if topic == result_config["state_topic"]
    )
    attributes = json.loads(
        Environment().from_string(result_config["json_attributes_template"]).render(value_json=payload)
    )
    assert attributes == {}
    help_doc = (ADDON.parents[1] / "docs" / "v2" / "native-ha-help.md").read_text(encoding="utf-8")
    assert "[lokální ovládání](local-control.md)" in help_doc
    assert "[režimy proxy](proxy_modes.md)" in help_doc

    mode_metadata = loader.lookup("tbl_box_prms", "MODE")
    assert mode_metadata is not None
    mode_config = next(config for config in configs if config.get("name") == mode_metadata["name_cs"])
    unknown = Environment().from_string(mode_config["value_template"]).render(value_json={"MODE": 99})
    assert unknown == "99"
