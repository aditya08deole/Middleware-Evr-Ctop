import pytest

from services.emqx_service import EMQXService, MQTT_POSITIONAL_FIELDS
from services.preprocess_service import PreprocessService


def _payload(device, feed, *, channel=None, service=None):
    service = service or PreprocessService()
    feed = {"entry_id": "1", **feed}
    ok, processed, error = service.preprocess_data(
        device["id"], {"feeds": [feed], "channel": channel}, device_data=device
    )
    assert ok, error
    return service.transform_to_ctop_format(device["id"], processed, device_data=device)


def _device(device_type, **fields):
    return {"id": "device", "device_type": device_type, "data_source": "emqx", **fields}


def _mqtt_feed(raw):
    return EMQXService()._mqtt_message_to_feed(raw, "device")


@pytest.mark.parametrize(
    ("device", "raw", "expected"),
    [
        (
            _device("EvaraTank", tank_height=100, distance_field="field2"),
            {"distance_cm": 42, "temperature_c": 25, "battery": 12},
            {"water_level": 58.0, "temperature": 25.0},
        ),
        (
            _device(
                "EvaraFlow", meter_reading_field="reading_8", flow_rate_field="field2"
            ),
            {"flow_rate": 0, "total_liters": 2099.37, "battery": 12},
            {"flow_rate": 0.0, "water_consumption": 2099.37},
        ),
        (
            _device("EvaraValve", liters_field="old_liters", flow_rate_field="field1"),
            {"flow_rate": 2.5, "liters_dispensed": 23, "battery": 12},
            {"flow_rate": 2.5, "liters": 23.0},
        ),
        (
            _device("EvaraDeep", distance_field="field1"),
            {"depth": 11.5, "battery": 12},
            {"distance": 11.5},
        ),
        (
            _device("EvaraTDS", temperature_field="field3", tds_field="old_tds"),
            {"temp_c": 23, "tds_ppm": 350, "battery": 12},
            {"temperature": 23.0, "tds": 350.0},
        ),
    ],
)
def test_recovers_named_sensor_values_without_using_generated_positions(
    device, raw, expected
):
    feed = _mqtt_feed(raw)
    assert _payload(device, feed) == [expected]
    # Existing SQLite queue entries have the original named keys, but no format marker.
    del feed[MQTT_POSITIONAL_FIELDS]
    assert _payload(device, feed) == [expected]


def test_fresh_mqtt_positions_remain_valid_with_metadata():
    device = _device("EvaraDeep", distance_field="field1")
    feed = _mqtt_feed({"field1": 13.5, "battery": 12, "node_id": "node"})
    assert _payload(device, feed) == [{"distance": 13.5}]


def test_explicit_named_mapping_wins_and_invalid_values_can_fall_back():
    device = _device("EvaraDeep", distance_field="custom_probe")
    assert _payload(device, _mqtt_feed({"custom_probe": 0, "depth": 14})) == [
        {"distance": 0.0}
    ]
    assert _payload(device, _mqtt_feed({"custom_probe": "nan", "depth": 14})) == [
        {"distance": 14.0}
    ]


def test_thingspeak_labels_recover_swapped_fields():
    device = _device(
        "EvaraTank",
        data_source="thingspeak",
        tank_height=100,
        distance_field="field1",
        temperature_field="field2",
    )
    data = {"field1": "25", "field2": "42"}
    labels = {"field1": "Temperature (C)", "field2": "Distance (cm)"}
    assert _payload(device, data, channel=labels) == [
        {"water_level": 58.0, "temperature": 25.0}
    ]
    assert _payload(device, data)[0]["temperature"] == 42.0


def test_missing_or_conflicting_fields_do_not_turn_into_guessed_readings(caplog):
    device = _device("EvaraValve", flow_rate_field="field1", liters_field="field2")
    assert _payload(device, _mqtt_feed({"flow_rate": 2, "total_liters": 900})) == []
    assert (
        _payload(
            device, _mqtt_feed({"flow_rate": 2, "liters": 10, "session_liters": 20})
        )
        == []
    )
    assert _payload(device, _mqtt_feed({"liters": 10, "battery": 12})) == []
    assert "conflicting sensor values" in caplog.text


def test_named_flow_can_use_previous_measured_total_but_needs_a_real_flow_rate():
    device = _device(
        "EvaraFlow", flow_rate_field="field1", meter_reading_field="reading_8"
    )
    service = PreprocessService()
    assert _payload(device, _mqtt_feed({"flow_rate": 3}), service=service) == []
    assert _payload(device, _mqtt_feed({"total_liters": 99}), service=service) == []
    assert _payload(device, _mqtt_feed({"flow_rate": 3}), service=service) == [
        {"flow_rate": 3.0, "water_consumption": 99.0}
    ]
    assert (
        _payload(
            device,
            _mqtt_feed({"flow_rate": 3, "total_liters": 100, "water_consumption": 105}),
            service=service,
        )
        == []
    )
