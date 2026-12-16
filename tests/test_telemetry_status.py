from datetime import datetime, timezone

from utils.telemetry_status import PreviewTelemetryMonitor, scheduler_status


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def test_scheduler_does_not_claim_old_or_failed_observations_are_live():
    now = 2_000_000_000
    device = {
        "last_sync_time": iso(now - 5),
        "last_reading_time": iso(now - 30),
        "last_status": "success",
    }
    assert scheduler_status(device, now) == "online"
    assert (
        scheduler_status({**device, "last_sync_time": iso(now - 181)}, now) == "unknown"
    )
    assert scheduler_status({**device, "last_status": "error"}, now) == "unknown"
    assert scheduler_status({**device, "last_reading_time": None}, now) == "unknown"
    assert (
        scheduler_status({**device, "last_reading_time": iso(now - 1801)}, now)
        == "unknown"
    )
    assert (
        scheduler_status(
            {**device, "last_status": "inactive", "last_reading_time": iso(now - 1801)},
            now,
        )
        == "offline"
    )


def test_preview_status_requires_a_successful_recent_check(tmp_path):
    monitor = PreviewTelemetryMonitor(lambda **kwargs: [], tmp_path / "history.json")
    device = {"id": "one"}
    now = 2_000_000_000
    assert monitor.status(device, now) == "unknown"
    monitor.observations["one"] = {
        "source": "thingspeak",
        "checked": now,
        "reading": now - 1801,
    }
    assert monitor.status(device, now) == "offline"
    assert monitor.status(device, now + 181) == "unknown"
    monitor.observations["one"] = {
        "source": "thingspeak",
        "checked": now,
        "reading": None,
        "has_feed": False,
    }
    assert monitor.status(device, now) == "online"
    monitor.observations["one"]["has_feed"] = True
    assert monitor.status(device, now) == "unknown"
    monitor.observations["one"] = {"source": "mqtt", "subscribed": now, "reading": None}
    assert monitor.status(device, now + 1799) == "online"
    assert monitor.status(device, now + 1801) == "offline"
    monitor.observations["one"]["reading"] = now - 3600
    assert monitor.status(device, now + 10) == "online"
    assert monitor.status(device, now + 1801) == "offline"
    assert monitor.last_reading(device) == iso(now - 3600)
    monitor.observations["one"]["reading"] = now + 1802
    assert monitor.status(device, now + 1803) == "online"
    monitor.observations.clear()
    assert monitor.status(device, now + 1804) == "unknown"


def test_mqtt_monitor_requires_subscription_and_live_message(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    import paho.mqtt.client as mqtt

    client = MagicMock()
    monkeypatch.setattr(mqtt, "Client", lambda **kwargs: client)
    monitor = PreviewTelemetryMonitor(lambda **kwargs: [], tmp_path / "history.json")
    device = {"id": "one", "emqx_broker_url": "broker", "emqx_topic": "sensor"}
    monitor._subscribe("one", device)
    assert monitor.status(device) == "unknown"
    client.on_connect(client, None, None, SimpleNamespace(is_failure=False), None)
    client.subscribe.assert_called_once()
    client.on_subscribe(client, None, 1, [SimpleNamespace(is_failure=False)], None)
    assert monitor.status(device) == "online"
    assert monitor.reason(device) == "Broker connected; waiting for a device reading."
    client.on_message(
        client, None, SimpleNamespace(retain=True, payload=b'{"value": 1}')
    )
    assert monitor.status(device) == "online"
    client.on_message(
        client, None, SimpleNamespace(retain=False, payload=b'{"value": 1}')
    )
    assert monitor.status(device) == "online"
    client.on_disconnect(client, None, None, None, None)
    assert monitor.status(device) == "unknown"
    assert "disconnected" in monitor.reason(device)
    client.on_subscribe(client, None, 1, [SimpleNamespace(is_failure=False)], None)
    assert monitor.status(device) == "online"
    replacement = MagicMock()
    monkeypatch.setattr(mqtt, "Client", lambda **kwargs: replacement)
    restarted = PreviewTelemetryMonitor(lambda **kwargs: [], tmp_path / "history.json")
    restarted._subscribe("one", device)
    replacement.on_subscribe(
        replacement, None, 1, [SimpleNamespace(is_failure=False)], None
    )
    assert restarted.status(device) == "online"
    assert (
        restarted.status(device, now=restarted.history["one"]["reading"] + 1801)
        == "offline"
    )
    changed = {**device, "emqx_topic": "different"}
    replacement2 = MagicMock()
    monkeypatch.setattr(mqtt, "Client", lambda **kwargs: replacement2)
    another = PreviewTelemetryMonitor(lambda **kwargs: [], tmp_path / "history.json")
    another._subscribe("one", changed)
    replacement2.on_subscribe(
        replacement2, None, 1, [SimpleNamespace(is_failure=False)], None
    )
    assert another.status(changed) == "online"
    assert "waiting" in another.reason(changed)
    client.on_connect(client, None, None, SimpleNamespace(is_failure=True), None)
    client.on_disconnect(client, None, None, None, None)
    assert "rejected the connection" in monitor.reason(device)


def test_last_reported_offline_is_shown_until_a_new_mqtt_reading(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    import time
    import paho.mqtt.client as mqtt

    now = int(time.time())
    device = {
        "id": "one",
        "emqx_broker_url": "broker",
        "emqx_topic": "sensor",
        "last_status": "inactive",
        "last_sync_time": iso(now - 3600),
        "last_processed_entry_id": str(now - 7200),
    }
    client = MagicMock()
    monkeypatch.setattr(mqtt, "Client", lambda **kwargs: client)
    monitor = PreviewTelemetryMonitor(lambda **kwargs: [], tmp_path / "history.json")
    monitor._subscribe("one", device)
    client.on_subscribe(client, None, 1, [SimpleNamespace(is_failure=False)], None)
    assert monitor.status(device) == "offline"
    assert monitor.offline_reported_at(device) == iso(now - 3600)
    assert monitor.last_reading(device) == iso(now - 7200)
    assert "Last reported" in monitor.reason(device)
    client.on_message(
        client, None, SimpleNamespace(retain=False, payload=b'{"value": 1}')
    )
    assert monitor.status(device) == "online"
    assert monitor.offline_reported_at(device) is None
