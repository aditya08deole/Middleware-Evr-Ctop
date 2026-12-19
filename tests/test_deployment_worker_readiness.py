from unittest.mock import Mock

import pytest

from scripts import check_telemetry_readiness as readiness
from services.emqx_service import EMQXService
from utils import delivery_config, scheduler_firestore
from utils.device_cache import device_cache


@pytest.mark.parametrize(
    ("role", "statuses", "expected"),
    [
        ("disabled-preview", ["online"], 1),
        ("waiting-for-worker", ["online"], 1),
        ("running", ["unknown"], 1),
        ("running", ["online", "unknown"], 0),
        ("standby", ["unknown"], 0),
        ("standby", [], 1),
    ],
)
def test_deployment_readiness_requires_the_correct_worker_role(
    monkeypatch, role, statuses, expected
):
    monkeypatch.setattr(readiness, "TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(readiness, "fetch_worker_role", lambda: role)
    monkeypatch.setattr(
        readiness,
        "fetch_devices",
        lambda: [{"telemetry_status": status} for status in statuses],
    )
    assert readiness.main() == expected


def test_configuration_refresh_reconnects_changed_mqtt_sources_only(monkeypatch):
    old = [
        {"id": "ed1", "data_source": "emqx", "emqx_topic": "old-topic"},
        {
            "id": "ed2",
            "data_source": "emqx",
            "emqx_topic": "same-topic",
            "ctop_targets": [],
        },
        {"id": "ed3", "data_source": "emqx", "emqx_topic": "disabled-topic"},
    ]
    new = [
        {**old[0], "emqx_topic": "new-topic"},
        {**old[1], "ctop_targets": [{"node_path": "/api/nodes/create-cin/81"}]},
    ]
    monkeypatch.setattr(scheduler_firestore, "telemetry_worker_active", lambda: True)
    monkeypatch.setattr(device_cache, "get_devices", Mock(side_effect=[old, new]))
    monkeypatch.setattr(delivery_config, "refresh_delivery_config", Mock())
    broker = Mock()
    monkeypatch.setattr(scheduler_firestore, "emqx_service", broker)

    scheduler_firestore.refresh_configuration_job()

    broker.subscribe_device.assert_called_once_with("ed1", new[0])
    broker.unsubscribe_device.assert_called_once_with("ed3")


def test_mqtt_client_identity_is_stable_per_installation(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    services = [EMQXService() for _ in range(3)]
    for service, directory in zip(services, (first, first, second)):
        service.use_installation_client_ids(directory)
    assert services[0]._client_id_prefix == services[1]._client_id_prefix
    assert services[0]._client_id_prefix != services[2]._client_id_prefix
