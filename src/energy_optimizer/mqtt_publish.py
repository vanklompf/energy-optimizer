"""MQTT heartbeat + Last-Will availability. Not a recommendation bus.

HA MQTT discovery previously created next-action / profit / confidence sensors.
Those entities are tombstoned (empty retained discovery configs) so Home Assistant
deletes them. The only live MQTT traffic is the non-retained watchdog heartbeat
and the availability Last-Will on ``<node>/status``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

import paho.mqtt.client as mqtt

logger = logging.getLogger(__name__)


# (component, object_id) for entities this app used to advertise. Empty retained
# payloads on their discovery config topics tell HA to delete the leftovers.
REMOVED_DISCOVERY_ENTITIES: tuple[tuple[str, str], ...] = (
    ("sensor", "next_action"),
    ("sensor", "next_action_power_kw"),
    ("sensor", "target_soc"),
    ("sensor", "expected_profit_today"),
    ("sensor", "decision_reason"),
    ("sensor", "confidence"),
    ("binary_sensor", "control_enabled"),
    ("sensor", "battery_control_state"),
)


@dataclass(slots=True)
class MqttConfig:
    host: str
    port: int = 1883
    username: str = ""
    password: str = ""
    tls: bool = False
    discovery_prefix: str = "homeassistant"
    node_id: str = "energy_optimizer"
    client_id: str = "energy_optimizer"


class MqttPublisher:
    def __init__(self, config: MqttConfig) -> None:
        self._cfg = config
        self._availability_topic = f"{config.node_id}/status"
        self._legacy_state_topic = f"{config.node_id}/state"
        self._legacy_battery_state_topic = f"{config.node_id}/battery_control/state"
        self._battery_heartbeat_topic = f"{config.node_id}/battery_control/heartbeat"
        self._client: mqtt.Client | None = None

    @property
    def battery_heartbeat_topic(self) -> str:
        return self._battery_heartbeat_topic

    def tombstone_discovery_topics(self) -> list[str]:
        return [
            self._discovery_topic(component, object_id)
            for component, object_id in REMOVED_DISCOVERY_ENTITIES
        ]

    def connect(self) -> None:
        client = mqtt.Client(  # type: ignore[misc]
            mqtt.CallbackAPIVersion.VERSION2,  # type: ignore[attr-defined]
            client_id=self._cfg.client_id,
        )
        if self._cfg.username:
            client.username_pw_set(self._cfg.username, self._cfg.password)
        if self._cfg.tls:
            client.tls_set()
        client.will_set(self._availability_topic, payload="offline", qos=1, retain=True)
        client.connect(self._cfg.host, self._cfg.port, keepalive=60)
        client.loop_start()
        self._client = client
        client.publish(self._availability_topic, "online", qos=1, retain=True)
        logger.info("MQTT connected to %s:%s", self._cfg.host, self._cfg.port)

    def disconnect(self) -> None:
        if self._client is not None:
            self._client.publish(self._availability_topic, "offline", qos=1, retain=True)
            self._client.loop_stop()
            self._client.disconnect()
            self._client = None

    def publish_discovery(self) -> None:
        """Tombstone removed HA MQTT entities; do not advertise new ones."""
        client = self._require_client()
        for topic in self.tombstone_discovery_topics():
            client.publish(topic, payload="", qos=1, retain=True)
        for topic in (self._legacy_state_topic, self._legacy_battery_state_topic):
            client.publish(topic, payload="", qos=1, retain=True)
        logger.info(
            "Published MQTT tombstones for %d removed discovery entities",
            len(REMOVED_DISCOVERY_ENTITIES),
        )

    def build_discovery_configs(self) -> dict[str, dict[str, object]]:
        """No live discovery entities remain. Tests assert this stays empty."""
        return {}

    def publish_battery_heartbeat(self, payload: dict[str, object]) -> None:
        """Publish a non-retained heartbeat so stale 'active' cannot outlive the process."""
        client = self._require_client()
        client.publish(
            self._battery_heartbeat_topic,
            json.dumps(payload),
            qos=1,
            retain=False,
        )

    def _discovery_topic(self, component: str, object_id: str) -> str:
        return f"{self._cfg.discovery_prefix}/{component}/{self._cfg.node_id}/{object_id}/config"

    def _require_client(self) -> mqtt.Client:
        if self._client is None:
            raise RuntimeError("MqttPublisher not connected")
        return self._client
