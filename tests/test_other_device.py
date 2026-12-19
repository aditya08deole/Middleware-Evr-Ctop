from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from flask import Flask, render_template

from models import Device, db
from routes import device_routes, device_routes_firestore
from services.ctop_service import CTOPService
from services.emqx_service import EMQXService
from services.preprocess_service import PreprocessService
from services.thingspeak_service import ThingSpeakService
from utils import scheduler_firestore


def _device(**overrides):
    return {
        "name": "Pressure 1",
        "device_type": "Other",
        "data_source": "thingspeak",
        "channel_id": "123",
        "api_key": "example-read-key",
        "ctop_url_1": "https://ctop.example.test/node/1",
        "auth_token": "example-bearer",
        "other_config": {
            "type_name": "Pressure Sensor",
            "fields": [
                {"source": "field1", "target": "pressure", "value_type": "number"},
                {"source": "field2", "target": "state", "value_type": "raw"},
            ],
        },
        **overrides,
    }


def _transform(service, feeds, device=None, device_id="dev1"):
    ok, entries, error = service.preprocess_data(device_id, {"feeds": feeds}, device)
    assert ok, error
    return service.transform_to_ctop_format(device_id, entries, device)


def test_other_device_routes_mqtt_keys_and_preserves_raw_json_scalars():
    device = _device(
        data_source="emqx",
        other_config={
            "type_name": "Pressure",
            "fields": [
                {"source": "pressure", "target": "p", "value_type": "raw"},
                {"source": "enabled", "target": "status", "value_type": "raw"},
                {"source": "serial", "target": "serial", "value_type": "raw"},
            ],
        },
    )
    mqtt = EMQXService()
    feed = mqtt._mqtt_message_to_feed(
        {"pressure": 21.5, "enabled": False, "serial": "001", "unmapped": 22}, "dev1"
    )
    assert _transform(PreprocessService(), [{**feed, "entry_id": "1"}], device) == [
        {"p": 21.5, "status": False, "serial": "001"}
    ]
    assert (
        _transform(
            PreprocessService(),
            [{**mqtt._mqtt_message_to_feed({"unmapped": 22}, "dev1"), "entry_id": "2"}],
            device,
        )
        == []
    )


@pytest.mark.parametrize(("method", "expected"), [("average", 5.0), ("median", 2.0)])
def test_other_device_filters_only_numeric_values_and_deduplicates_retries(
    method, expected
):
    service = PreprocessService()
    device = _device(filtering_method=method, filter_window=3)
    feeds = [
        {"entry_id": "1", "field1": "1", "field2": "READY"},
        {"entry_id": "2", "field1": "2", "field2": "READY"},
        {"entry_id": "3", "field1": "12", "field2": "ALARM"},
    ]
    _transform(service, [feeds[0]], device)
    _transform(service, [feeds[1]], device)
    _transform(service, [feeds[1]], device)
    assert _transform(service, [feeds[2]], device) == [
        {"pressure": expected, "state": "ALARM"}
    ]


def test_other_device_sqlite_create_edit_and_delivery_credentials(app, monkeypatch):
    monkeypatch.setenv("USE_FIREBASE", "false")
    app.register_blueprint(device_routes.device_bp)
    client = app.test_client()
    response = client.post("/devices/", json=_device())
    assert response.status_code == 201, response.json
    device_id = response.json["data"]["id"]

    changed = _device()["other_config"]
    changed["fields"][0]["source"] = "field3"
    response = client.put(f"/devices/{device_id}", json={"other_config": changed})
    assert response.status_code == 200, response.json
    db.session.expire_all()
    assert db.session.get(Device, device_id).other_config == changed
    payloads = _transform(
        PreprocessService(),
        [{"entry_id": "1", "field1": "5", "field3": "12.25"}],
        device_id=device_id,
    )
    assert payloads == [{"pressure": 12.25}]

    ts = ThingSpeakService()
    with patch.object(
        ts.session, "get", return_value=Mock(ok=True, status_code=200)
    ) as get:
        get.return_value.json.return_value = {"feeds": []}
        ts.fetch_data(device_id)
    assert get.call_args.kwargs["params"]["api_key"] == "example-read-key"

    ctop = CTOPService()
    with patch.object(
        ctop, "_send_with_retry", return_value=(True, {"status_code": 201}, None)
    ) as send:
        assert ctop.send_to_ctop(device_id, payload=payloads[0])["success"]
    assert send.call_args.args[2]["Authorization"] == "Bearer example-bearer"


def test_other_device_firestore_create_update_and_reject_duplicate_ctop_keys():
    app = Flask(__name__)
    routes = device_routes_firestore
    app.register_blueprint(routes.device_bp)
    client = app.test_client()
    initial = _device()
    with (
        patch.object(
            routes.firestore_service, "create_device", return_value="dev1"
        ) as create,
        patch.object(routes.local_device_store, "add_device", return_value=True),
        patch.object(routes.firestore_service, "create_log"),
        patch.object(scheduler_firestore, "process_device_safe"),
        patch.object(routes.firestore_service, "get_device", return_value=initial),
        patch.object(
            routes.firestore_service, "update_device", return_value=True
        ) as update,
        patch.object(
            routes.local_device_store, "update_device_fields", return_value=True
        ),
        patch.object(
            routes.local_device_store, "get_device_by_id", return_value=initial
        ),
    ):
        response = client.post("/devices/", json=initial)
        assert response.status_code == 201, response.json
        assert create.call_args.args[0]["other_config"] == initial["other_config"]
        changed = _device()["other_config"]
        changed["type_name"] = "Updated Pressure Sensor"
        assert (
            client.put("/devices/dev1", json={"other_config": changed}).status_code
            == 200
        )
        assert update.call_args.args[1]["other_config"] == changed
        changed["fields"][1]["target"] = "pressure"
        assert (
            client.put("/devices/dev1", json={"other_config": changed}).status_code
            == 400
        )
        assert update.call_count == 1


def test_other_option_renders_in_add_wizard_and_edit_views():
    app = Flask(
        __name__, template_folder=str(Path(__file__).resolve().parents[1] / "templates")
    )
    cases = [
        ("add_device.html", None),
        ("add_device_multi.html", None),
        ("add_device.html", {"id": 123, **_device()}),
    ]
    with app.test_request_context():
        for template, device in cases:
            html = render_template(template, device=device)
            assert 'value="Other"' in html
            assert html.count('id="other-device-fields"') == 1
            if device:
                assert 'value="Pressure Sensor"' in html
                assert 'value="Other" selected' in html
