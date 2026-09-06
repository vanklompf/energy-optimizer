from __future__ import annotations

import json

import paho.mqtt.client as mqtt

from energy_optimizer.mqtt_publish import (
    REMOVED_DISCOVERY_ENTITIES,
    MqttConfig,
    MqttPublisher,
)


class _FakeMqttClient:
    def __init__(self) -> None:
        self.published: list[tuple[str, str, int, bool]] = []

    def is_connected(self) -> bool:
        return True

    def publish(
        self, topic: str, payload: str = "", qos: int = 0, retain: bool = False
    ) -> mqtt.MQTTMessageInfo:
        self.published.append((topic, payload, qos, retain))
        return mqtt.MQTTMessageInfo(len(self.published))


def test_discovery_no_longer_advertises_recommendation_entities() -> None:
    pub = MqttPublisher(MqttConfig(host="localhost", node_id="energy_optimizer"))
    assert pub.build_discovery_configs() == {}


def test_tombstone_topics_cover_removed_recommendation_and_control_entities() -> None:
    pub = MqttPublisher(MqttConfig(host="localhost", node_id="energy_optimizer"))
    topics = pub.tombstone_discovery_topics()
    assert "homeassistant/sensor/energy_optimizer/next_action/config" in topics
    assert "homeassistant/sensor/energy_optimizer/next_action_power_kw/config" in topics
    assert "homeassistant/sensor/energy_optimizer/target_soc/config" in topics
    assert "homeassistant/sensor/energy_optimizer/expected_profit_today/config" in topics
    assert "homeassistant/sensor/energy_optimizer/decision_reason/config" in topics
    assert "homeassistant/sensor/energy_optimizer/confidence/config" in topics
    assert "homeassistant/binary_sensor/energy_optimizer/control_enabled/config" in topics
    assert "homeassistant/sensor/energy_optimizer/battery_control_state/config" in topics
    assert len(topics) == len(REMOVED_DISCOVERY_ENTITIES) == 8


def test_publish_discovery_sends_empty_retained_tombstones() -> None:
    pub = MqttPublisher(MqttConfig(host="localhost", node_id="energy_optimizer"))
    client = _FakeMqttClient()
    pub._client = client  # type: ignore[assignment]
    pub.publish_discovery()

    by_topic = {topic: (payload, qos, retain) for topic, payload, qos, retain in client.published}
    for topic in pub.tombstone_discovery_topics():
        payload, qos, retain = by_topic[topic]
        assert payload == ""
        assert qos == 1
        assert retain is True
    for legacy in (
        "energy_optimizer/state",
        "energy_optimizer/battery_control/state",
    ):
        payload, qos, retain = by_topic[legacy]
        assert payload == ""
        assert qos == 1
        assert retain is True


def test_heartbeat_is_non_retained_watchdog_ingest() -> None:
    pub = MqttPublisher(MqttConfig(host="localhost", node_id="energy_optimizer"))
    assert pub.battery_heartbeat_topic == "energy_optimizer/battery_control/heartbeat"
    client = _FakeMqttClient()
    pub._client = client  # type: ignore[assignment]
    pub.publish_battery_heartbeat({"ts": "2026-08-31T12:00:00+00:00", "state": "LOCAL_MSC"})
    topic, payload, qos, retain = client.published[0]
    assert topic == "energy_optimizer/battery_control/heartbeat"
    assert json.loads(payload)["state"] == "LOCAL_MSC"
    assert qos == 1
    assert retain is False
