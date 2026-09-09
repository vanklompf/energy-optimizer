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
from typing import Any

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
    ("sensor", "actual_cost_today"),
    ("sensor", "missed_opportunity_today"),
    ("binary_sensor", "battery_control_armed"),
    ("binary_sensor", "battery_control_lease_held"),
    ("binary_sensor", "battery_control_watchdog_healthy"),
    ("sensor", "battery_control_effective"),
    ("sensor", "battery_control_last_result"),
    ("sensor", "battery_control_blockers"),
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
        self._battery_heartbeat_topic = f"{config.node_id}/battery_control/heartbeat"
        self._client: mqtt.Client | None = None
        self._last_heartbeat: mqtt.MQTTMessageInfo | None = None

    @property
    def connected(self) -> bool:
        return self._client is not None and self._client.is_connected()

    @property
    def heartbeat_published(self) -> bool:
        """Whether the latest heartbeat was acknowledged, not merely queued.

        This is transport evidence, not evidence that HA accepted the heartbeat.
        """
        info = self._last_heartbeat
        return bool(
            self.connected
            and info is not None
            and info.rc == mqtt.MQTT_ERR_SUCCESS
            and info.is_published()
        )

    @property
    def battery_heartbeat_topic(self) -> str:
        return self._battery_heartbeat_topic

    def tombstone_discovery_topics(self) -> list[str]:
        return [
            self._discovery_topic(component, object_id)
            for component, object_id in REMOVED_DISCOVERY_ENTITIES
        ]

    def connect(self) -> None:
        if self._client is not None:
            return
        client = mqtt.Client(  # type: ignore[misc]
            mqtt.CallbackAPIVersion.VERSION2,  # type: ignore[attr-defined]
            client_id=self._cfg.client_id,
        )
        self._client = client
        try:
            if self._cfg.username:
                client.username_pw_set(self._cfg.username, self._cfg.password)
            if self._cfg.tls:
                client.tls_set()
            client.will_set(self._availability_topic, payload="offline", qos=1, retain=True)
            client.on_connect = self._on_connect
            # types-paho-mqtt still describes the v1 callback API.
            client.on_disconnect = self._on_disconnect  # type: ignore[assignment]
            client.on_connect_fail = self._on_connect_fail
            client.reconnect_delay_set(min_delay=1, max_delay=60)
            # Bound pending QoS 1 traffic during a connection-loss race.
            client.max_queued_messages_set(32)
            client.connect_async(self._cfg.host, self._cfg.port, keepalive=60)
            # Paho's threaded loop retries even the first connection failure.
            if client.loop_start() != mqtt.MQTT_ERR_SUCCESS:
                raise RuntimeError("MQTT network loop failed to start")
        except BaseException:
            self.disconnect()
            raise
        logger.info(
            "MQTT configured for %s:%s; connecting asynchronously", self._cfg.host, self._cfg.port
        )

    def _on_connect(
        self, client: mqtt.Client, userdata: Any, flags: Any, reason_code: Any, properties: Any
    ) -> None:
        if client is not self._client:
            return
        if reason_code != 0:
            logger.warning("MQTT connection rejected: %s", reason_code)
            return
        logger.info("MQTT connected to %s:%s", self._cfg.host, self._cfg.port)
        client.publish(self._availability_topic, "online", qos=1, retain=True)
        self.publish_discovery()
        # Only the controller may produce heartbeats, after its safety checks.

    def _on_connect_fail(self, client: mqtt.Client, userdata: Any) -> None:
        if client is self._client:
            logger.warning("MQTT connection failed; network loop will retry with backoff")

    def _on_disconnect(
        self, client: mqtt.Client, userdata: Any, flags: Any, reason_code: Any, properties: Any
    ) -> None:
        if client is self._client:
            self._last_heartbeat = None
            logger.info("MQTT disconnected: %s", reason_code)

    def disconnect(self) -> None:
        client, self._client = self._client, None
        self._last_heartbeat = None
        if client is not None:
            try:
                if client.is_connected():
                    client.publish(self._availability_topic, "offline", qos=1, retain=True)
            finally:
                try:
                    # Interrupt reconnect backoff before joining the network loop.
                    client.disconnect()
                finally:
                    client.loop_stop()

    def publish_discovery(self) -> None:
        """Tombstone removed HA MQTT entities; do not advertise new ones."""
        client = self._require_client()
        for topic in self.tombstone_discovery_topics():
            client.publish(topic, payload="", qos=1, retain=True)
        logger.info(
            "Published MQTT tombstones for %d removed discovery entities",
            len(REMOVED_DISCOVERY_ENTITIES),
        )

    def build_discovery_configs(self) -> dict[str, dict[str, object]]:
        """No live discovery entities remain. Tests assert this stays empty."""
        return {}

    def publish_battery_heartbeat(self, payload: dict[str, object]) -> bool:
        """Publish a non-retained heartbeat so stale 'active' cannot outlive the process."""
        self._last_heartbeat = None
        if not self.connected:
            return False
        client = self._require_client()
        info = client.publish(
            self._battery_heartbeat_topic,
            json.dumps(payload),
            qos=1,
            retain=False,
        )
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            logger.warning("MQTT heartbeat not accepted: %s", info.rc)
            return False
        self._last_heartbeat = info
        return True

    def _discovery_topic(self, component: str, object_id: str) -> str:
        return f"{self._cfg.discovery_prefix}/{component}/{self._cfg.node_id}/{object_id}/config"

    def _require_client(self) -> mqtt.Client:
        if self._client is None:
            raise RuntimeError("MqttPublisher not connected")
        return self._client
