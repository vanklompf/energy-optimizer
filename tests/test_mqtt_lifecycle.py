from __future__ import annotations

import asyncio
import datetime as dt
import threading
from types import SimpleNamespace

import paho.mqtt.client as mqtt
import pytest

from energy_optimizer.config import Settings
from energy_optimizer.control_store import ensure_controller_state, try_acquire_lease
from energy_optimizer.mqtt_publish import MqttConfig, MqttPublisher
from energy_optimizer.service import Service
from energy_optimizer.store import Store


class FakeClient:
    def __init__(self, *args, **kwargs):
        self.connected = False
        self.running = False
        self.starts = 0
        self.calls = []
        self.published = []
        self.rc = mqtt.MQTT_ERR_SUCCESS
        self.acked = False
        self.fail_at = None

    def username_pw_set(self, *args):
        self.calls.append("credentials")

    def tls_set(self):
        if self.fail_at == "tls":
            raise ValueError("TLS setup failed")

    def will_set(self, *args, **kwargs):
        self.will = (args, kwargs)

    def reconnect_delay_set(self, **kwargs):
        self.backoff = kwargs

    def max_queued_messages_set(self, limit):
        self.queue_limit = limit

    def connect(self, *args, **kwargs):
        pytest.fail("Blocking connect must not be used")

    def connect_async(self, *args, **kwargs):
        self.calls.append("connect_async")
        if self.fail_at == "connect_async":
            raise ValueError("Invalid configuration")

    def loop_start(self):
        self.starts += 1
        self.running = True
        return mqtt.MQTT_ERR_INVAL if self.fail_at == "loop_start" else mqtt.MQTT_ERR_SUCCESS

    def is_connected(self):
        return self.connected

    def connack(self, reason=0):
        self.connected = reason == 0
        self.on_connect(self, None, None, reason, None)

    def lose_connection(self):
        self.connected = False
        self.on_disconnect(self, None, None, 1, None)

    def publish(self, topic, payload="", qos=0, retain=False):
        self.published.append((topic, payload, qos, retain))
        return SimpleNamespace(rc=self.rc, is_published=lambda: self.acked)

    def disconnect(self):
        self.calls.append("disconnect")
        self.connected = False

    def loop_stop(self):
        self.calls.append("loop_stop")
        self.running = False


@pytest.fixture
def client(monkeypatch):
    client = FakeClient()
    clients = []

    def create(*args, **kwargs):
        clients.append(client)
        assert len(clients) == 1, "Duplicate MQTT client"
        return client

    monkeypatch.setattr("energy_optimizer.mqtt_publish.mqtt.Client", create)
    return client


@pytest.fixture
def service():
    store = Store(":memory:")
    store.create_all()
    service = Service(Settings(mqtt_enabled=True, mqtt_host="fake.invalid"), store)
    yield service
    service.stop_mqtt()
    store.engine.dispose()


async def test_startup_outage_recovers_with_one_loop_and_no_offline_heartbeat(client, service):
    service.start_mqtt()
    pub = service._mqtt
    assert pub is not None  # Configured is not connected or published.
    assert not pub.connected
    assert not pub.heartbeat_published
    for _ in range(5):
        client.on_connect_fail(client, None)
        service.start_mqtt()
        pub.connect()
        assert not pub.publish_battery_heartbeat({"state": "LOCAL_MSC"})
    assert not client.published
    assert client.starts == 1
    assert client.calls == ["connect_async"]
    assert client.backoff == {"min_delay": 1, "max_delay": 60}
    assert client.queue_limit == 32

    progressed = asyncio.Event()
    asyncio.get_running_loop().call_soon(progressed.set)
    await asyncio.wait_for(progressed.wait(), timeout=1)
    client.connack(reason=5)
    assert not client.published
    client.connack()
    assert pub.connected
    assert not pub.heartbeat_published
    assert not any(topic == pub.battery_heartbeat_topic for topic, *_ in client.published)
    assert pub.publish_battery_heartbeat({"state": "LOCAL_MSC"})
    assert not pub.heartbeat_published  # Queuing is not PUBACK.
    client.acked = True
    assert pub.heartbeat_published
    client.lose_connection()
    assert not pub.heartbeat_published
    count = len(client.published)
    assert not pub.publish_battery_heartbeat({"state": "LOCAL_MSC"})
    assert len(client.published) == count
    client.connack()
    assert not pub.heartbeat_published
    assert client.starts == 1
    client.rc = mqtt.MQTT_ERR_QUEUE_SIZE
    assert not pub.publish_battery_heartbeat({"state": "LOCAL_MSC"})
    assert not pub.heartbeat_published


@pytest.mark.parametrize("enabled,host", [(False, "fake.invalid"), (True, "")])
def test_disabled_never_connects(client, service, enabled, host):
    service.settings.mqtt_enabled = enabled
    service.settings.mqtt_host = host
    service.start_mqtt()
    assert service._mqtt is None
    assert client.starts == 0
    assert not client.calls


@pytest.mark.parametrize("connected", [False, True])
def test_shutdown_stops_retry_and_ignores_late_connack(client, service, connected):
    service.start_mqtt()
    pub = service._mqtt
    if connected:
        client.connack()
    service.stop_mqtt()
    service.stop_mqtt()
    assert client.calls[-2:] == ["disconnect", "loop_stop"]
    assert not client.running
    assert service._mqtt is None
    assert not pub.connected
    count = len(client.published)
    client.connack()
    assert len(client.published) == count
    assert not pub.heartbeat_published
    assert client.will == (("energy_optimizer/status",), {
        "payload": "offline", "qos": 1, "retain": True,
    })


@pytest.mark.parametrize("fail_at", ["tls", "connect_async", "loop_start"])
def test_partial_initialization_is_cleaned_up(client, service, fail_at):
    service.settings.mqtt_tls = True
    client.fail_at = fail_at
    service.start_mqtt()
    assert service._mqtt is None
    assert not client.running
    assert client.calls[-2:] == ["disconnect", "loop_stop"]


@pytest.mark.parametrize("block", [None, "stale", "no_progress", "unhealthy", "lease", "recovery"])
async def test_reconnection_preserves_controller_heartbeat_checks(client, service, block):
    now = dt.datetime.now(dt.UTC)
    service._battery_lease_healthy = block != "unhealthy"
    service._last_battery_cycle_at = (
        None if block == "no_progress"
        else now - dt.timedelta(seconds=120) if block == "stale" else now
    )
    with service.store.session() as session:
        if block != "lease":
            assert try_acquire_lease(session, owner_id=service.controller_owner_id, ttl_seconds=120)
        if block == "recovery":
            ensure_controller_state(session).state = "RECOVERY_REQUIRED"
    service.start_mqtt()
    await service.publish_battery_heartbeat()
    assert not client.published
    client.connack()
    client.lose_connection()
    client.connack()
    pub = service._mqtt
    assert not any(topic == pub.battery_heartbeat_topic for topic, *_ in client.published)
    await service.publish_battery_heartbeat()
    heartbeats = [msg for msg in client.published if msg[0] == pub.battery_heartbeat_topic]
    assert len(heartbeats) == (1 if block is None else 0)
    if heartbeats:
        assert heartbeats[0][2:] == (1, False)


def test_disconnect_still_stops_loop_if_offline_publish_raises(client, monkeypatch):
    pub = MqttPublisher(MqttConfig(host="fake.invalid"))
    pub.connect()
    client.connack()

    def fail(*args, **kwargs):
        raise RuntimeError("publish failed")

    monkeypatch.setattr(client, "publish", fail)
    with pytest.raises(RuntimeError, match="publish failed"):
        pub.disconnect()
    assert not client.running
    assert pub._client is None
    assert client.calls[-2:] == ["disconnect", "loop_stop"]


async def test_real_paho_loop_retries_initial_failure_and_stops_without_network(monkeypatch):
    failed = threading.Event()
    attempts = []
    real_client = mqtt.Client

    class OfflineClient(real_client):
        def reconnect(self):
            attempts.append(1)
            failed.set()
            raise OSError("fake broker unavailable")

    monkeypatch.setattr("energy_optimizer.mqtt_publish.mqtt.Client", OfflineClient)
    pub = MqttPublisher(MqttConfig(host="fake.invalid"))
    pub.connect()
    client = pub._client
    try:
        assert await asyncio.to_thread(failed.wait, 2)
        assert client._thread is not None
        assert client._thread.is_alive()
        assert not pub.connected
        assert not pub.publish_battery_heartbeat({"state": "LOCAL_MSC"})
    finally:
        await asyncio.to_thread(pub.disconnect)
    assert client._thread is None
    assert len(attempts) == 1
