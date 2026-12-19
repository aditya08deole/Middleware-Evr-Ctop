import json
import math
import re
import threading
from collections import deque
from datetime import datetime
from models import db, Device, ProcessedData
from services.emqx_service import MQTT_POSITIONAL_FIELDS

# Matches a ThingSpeak-style positional field name (field1-field8). EMQX
# named-key payloads get these synthesized too (see EMQXService.
# _mqtt_message_to_feed), but that mapping is assigned from whichever keys
# happen to be present in the first message seen after each process
# restart — not a stable, documented contract — so a device's *_field config
# still pointing at one of these is a strong signal of a guessed/leftover
# mapping rather than an intentional one. See _check_emqx_field_mapping.
_FIELDN_PATTERN = re.compile(r"^field[1-8]$")

# Metadata/synthesized keys that never indicate a genuine named-key payload
# on their own — present in every EMQX feed regardless of device schema.
_EMQX_FEED_METADATA_KEYS = {
    "created_at",
    "entry_id",
    "timestamp",
    "device_id",
    "id",
    MQTT_POSITIONAL_FIELDS,
}


def _field_name(value):
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


# Only names that describe the same measurement in the same units belong here.
# In particular, a tank's water level is not the sensor's air gap.
_DISTANCE = frozenset(
    ("distance", "distancecm", "rawdistance", "rawdistancecm", "distancerawcm")
)
_TEMPERATURE = frozenset(
    ("temperature", "temperaturec", "temperaturecelsius", "temp", "tempc")
)
_FLOW_RATE = frozenset(("flowrate",))

_SENSOR_NAMES = {
    "EvaraTank": {"distance_field": _DISTANCE, "temperature_field": _TEMPERATURE},
    "EvaraFlow": {
        "flow_rate_field": _FLOW_RATE | {"flowratem3hr", "flowratem3h"},
        "meter_reading_field": frozenset(
            ("totalliters", "totallitres", "waterconsumption", "meterreading")
        ),
    },
    "EvaraValve": {
        "flow_rate_field": _FLOW_RATE | {"flowratelpm", "flowratelmin"},
        "liters_field": frozenset(
            (
                "liters",
                "litres",
                "litersdispensed",
                "litresdispensed",
                "sessionliters",
                "sessionlitres",
            )
        ),
    },
    "EvaraDeep": {"distance_field": _DISTANCE | {"depth", "depthcm"}},
    "EvaraTDS": {
        "temperature_field": _TEMPERATURE,
        "tds_field": frozenset(("tds", "tdsppm", "totaldissolvedsolids")),
    },
}

# Default outbound CTOP JSON key for each (device_type, internal processed
# field) — the payload shape CTOP's API expected when this was written.
# The left-hand internal field names (Level, Temperature, ...) come from
# the _preprocess_* methods below and are not configurable; the right-hand
# CTOP key names are, via Settings → CTOP Parameter Mapping, so a schema
# change on CTOP's end (e.g. the dev environment expecting different key
# names than production did) doesn't require a code change. See
# set_ctop_field_map_overrides()/get_ctop_field_map() below — app.py loads
# any saved overrides into the cache at startup, and settings_routes.py
# refreshes it immediately whenever the mapping is saved.
DEFAULT_CTOP_FIELD_MAP = {
    "EvaraTank": {"Level": "water_level", "Temperature": "temperature"},
    # "water_consumption" with the underscore is what CTOP actually
    # requires — confirmed live against dev-ctop.iiit.ac.in, whose own
    # sample request for a flow node posts {"flow_rate": ..,
    # "water_consumption": ..}. This default previously read
    # "waterconsumption" and was masked in production only by a saved
    # Settings → CTOP Parameter Mapping override correcting it; resetting
    # or losing that settings document silently reverted every EvaraFlow
    # device to the unusable key and produced "Missing parameter
    # water_consumption" 400s, with the code's own default being the cause.
    "EvaraFlow": {"FlowRate": "flow_rate", "MeterReading": "water_consumption"},
    "EvaraValve": {"FlowRate": "flow_rate", "Liters": "liters"},
    "EvaraDeep": {"Distance": "distance"},
    "EvaraTDS": {"Temperature": "temperature", "TDS": "tds"},
}

_ctop_field_map_overrides = {}
_ctop_field_map_lock = threading.Lock()


def set_ctop_field_map_overrides(overrides):
    """Replace the in-memory override cache. `overrides` has the same
    shape as DEFAULT_CTOP_FIELD_MAP (device_type -> {internal_field:
    ctop_key}) but only needs to contain the keys actually being
    overridden — anything missing falls back to the default."""
    global _ctop_field_map_overrides
    with _ctop_field_map_lock:
        _ctop_field_map_overrides = overrides or {}


def get_ctop_field_map():
    """Current effective CTOP field map: DEFAULT_CTOP_FIELD_MAP with any
    Settings overrides merged in per device type. Always returns every
    known device type/field, even if no override was ever saved."""
    with _ctop_field_map_lock:
        overrides = dict(_ctop_field_map_overrides)
    merged = {}
    for device_type, default_fields in DEFAULT_CTOP_FIELD_MAP.items():
        merged[device_type] = {**default_fields, **(overrides.get(device_type) or {})}
    return merged


class PreprocessService:
    """Service for preprocessing and transforming ThingSpeak data"""

    def __init__(self):
        # Default field mappings for unknown device types (field1-8 → fieldN passthrough)
        self.field_mappings = {f"field{i}": f"field{i}" for i in range(1, 9)}

        # Per-(device_id, field_key) rolling history of raw values, used by
        # _apply_streaming_filter for median/average smoothing that persists
        # across calls. A single preprocess_data() call almost always sees
        # just one new reading (ThingSpeak fetches results=1; EMQX delivers
        # ~1 buffered message per instant-trigger), so filtering computed
        # only from that call's own feeds always collapsed the configured
        # window down to 1 — i.e. the configured filter had no smoothing
        # effect at all in the common case. This service instance is a
        # long-lived singleton (one per process, reused every scheduler
        # tick), so keeping history here lets the window actually span
        # consecutive polls.
        self._filter_history = {}
        self._filtered_entries = {}
        self._filter_history_lock = threading.Lock()
        # Bound history length regardless of configured filter_window so a
        # large/misconfigured window can't grow memory unbounded per device.
        self._MAX_FILTER_HISTORY = 50

        # Last known-good cumulative reading per (device_id, field_key) —
        # e.g. EvaraFlow's meter_reading_field. Some flow-meter firmware
        # only includes the cumulative total on a slower cadence than
        # flow_rate (or sends it as JSON null on lighter "heartbeat"
        # messages), so a given MQTT message can carry a real flow_rate
        # with no meter reading at all. CTOP's API requires both fields on
        # every payload — see _preprocess_evaraflow below — so a missing
        # cumulative total falls back to the last real one seen for this
        # device rather than omitting the field outright (which produced
        # "HTTP 400: Missing parameter water_consumption" even though
        # nothing was actually wrong with the device).
        self._last_cumulative_value = {}
        self._last_cumulative_lock = threading.Lock()

        # Devices already warned about a guessed EMQX field mapping (see
        # _check_emqx_field_mapping) — logged once per device, not every
        # 15-second tick, to avoid spamming the log for a condition that
        # won't change tick-to-tick without a config edit.
        self._warned_emqx_field_mapping = set()
        self._warned_emqx_field_mapping_lock = threading.Lock()
        self._warned_unresolved_fields = set()

    def preprocess_data(self, device_id, raw_data, device_data=None):
        """
        Preprocess raw ThingSpeak data

        Args:
            device_id: ID of the device
            raw_data: Raw JSON data from ThingSpeak
            device_data: Optional device dictionary (for Firestore mode)

        Returns:
            tuple: (success: bool, processed_data: list, error: str or None)
        """
        if device_data:
            from models.dataclass_models import DeviceModel

            device = DeviceModel.from_dict(device_data)
        else:
            device = db.session.get(Device, device_id)

        if not device:
            return False, None, "Device not found"

        if not raw_data or "feeds" not in raw_data:
            return False, None, "Invalid data format: missing 'feeds'"

        processed_entries = []
        skipped_count = 0

        try:
            feeds = raw_data["feeds"]
            channel = raw_data.get("channel")
            labels = (
                {
                    key: _field_name(value)
                    for key, value in channel.items()
                    if _FIELDN_PATTERN.fullmatch(key)
                }
                if isinstance(channel, dict)
                else {}
            )
            preprocessors = {
                "EvaraTank": self._preprocess_evaratank,
                "EvaraFlow": self._preprocess_evaraflow,
                "EvaraValve": self._preprocess_evaravalve,
                "EvaraDeep": self._preprocess_evaradeep,
                "EvaraTDS": self._preprocess_evaratds,
            }
            if device.device_type in preprocessors:
                self._check_emqx_field_mapping(device_id, device, feeds)
                processed_entries = preprocessors[device.device_type](
                    device_id, device, feeds, labels
                )
            elif device.device_type == "Other":
                processed_entries = self._preprocess_other(device_id, device, feeds)
                skipped_count = len(feeds) - len(processed_entries)
            else:
                # Default passthrough preprocessing for unrecognized device types
                logger = self._get_logger()
                logger.warning(
                    f"Unknown device_type '{device.device_type}' for device {getattr(device, 'id', device_id)} — using generic field passthrough."
                )
                for feed in feeds:
                    processed = self._process_feed(feed, device)

                    if processed:
                        processed_entries.append(processed)
                    else:
                        skipped_count += 1

            # Log preprocessing
            self._log_preprocess(device, len(processed_entries), skipped_count, None)

            return True, processed_entries, None

        except Exception as e:
            error = f"Preprocessing error: {str(e)}"
            self._log_preprocess(device, 0, 0, error)
            return False, None, error

    def _preprocess_other(self, device_id, device, feeds):
        """Route configured scalar values, applying only the selected filter."""
        feeds = [feed for feed in feeds if feed.get("entry_id")]
        payloads = [{} for _ in feeds]
        method = device.filtering_method
        window = device.filter_window or 5
        for mapping in device.other_config.get("fields", []):
            source, target = mapping["source"], mapping["target"]
            use_number = mapping["value_type"] == "number"
            values = [
                (
                    None
                    if _FIELDN_PATTERN.fullmatch(source)
                    and self._is_named_mqtt_feed(device, feed)
                    else feed.get(source)
                )
                for feed in feeds
            ]
            if method in ("average", "median"):
                # Keep each mapping's history separate, including after a source edit.
                source_id = (
                    (device.emqx_broker_url, device.emqx_topic)
                    if device.data_source == "emqx"
                    else device.channel_id
                )
                key = (
                    "other",
                    device.data_source,
                    source_id,
                    source,
                    target,
                    method,
                    window,
                )
                numbers = self._apply_streaming_filter(
                    device_id,
                    key,
                    [self._safe_numeric(value) for value in values],
                    window,
                    method,
                    entry_ids=[str(feed["entry_id"]) for feed in feeds],
                )
            else:
                numbers = [
                    self._safe_numeric(value) if use_number else None
                    for value in values
                ]

            for payload, value, number in zip(payloads, values, numbers):
                if number is not None:
                    payload[target] = float(number)
                elif not use_number and (
                    isinstance(value, (str, int, bool))
                    or isinstance(value, float)
                    and math.isfinite(value)
                ):
                    payload[target] = value

        return [
            {
                "entry_id": feed["entry_id"],
                "LCT": (
                    self._parse_timestamp(feed.get("created_at"))
                    if feed.get("created_at")
                    else None
                ),
                "CTOPFields": payload,
            }
            for feed, payload in zip(feeds, payloads)
            if payload
        ]

    @staticmethod
    def _is_named_mqtt_feed(device, feed):
        if getattr(device, "data_source", None) != "emqx":
            return False
        if MQTT_POSITIONAL_FIELDS in feed:
            return not feed[MQTT_POSITIONAL_FIELDS]
        # Older queued rows have no marker. Their original named keys are
        # still available alongside the generated field slots.
        return any(
            key not in _EMQX_FEED_METADATA_KEYS and not _FIELDN_PATTERN.fullmatch(key)
            for key in feed
        )

    def _check_emqx_field_mapping(self, device_id, device, feeds):
        """Explain why generated MQTT slots are ignored for known device types."""
        guessed = [
            f"{attr}={getattr(device, attr)}"
            for attr in _SENSOR_NAMES[device.device_type]
            if _FIELDN_PATTERN.fullmatch(getattr(device, attr) or "")
        ]
        if not guessed or not any(
            self._is_named_mqtt_feed(device, feed) for feed in feeds
        ):
            return

        with self._warned_emqx_field_mapping_lock:
            if device_id in self._warned_emqx_field_mapping:
                return
            self._warned_emqx_field_mapping.add(device_id)

        self._get_logger().warning(
            "EMQX device %s (%s): %s use positional field-N names. "
            "Generated positions are ignored for named MQTT readings. "
            "The middleware resolves recognized sensor names such as flow_rate.",
            device.name,
            device_id,
            ", ".join(guessed),
        )

    def _sensor_value(self, device_id, device, feed, attr, labels):
        fields = _SENSOR_NAMES[device.device_type]
        aliases = fields[attr]
        configured = getattr(device, attr)
        named_mqtt = self._is_named_mqtt_feed(device, feed)
        labels = labels or {}
        configured_name = labels.get(configured, _field_name(configured))
        wrong_sensor = any(
            configured_name in other_names
            for other_attr, other_names in fields.items()
            if other_attr != attr
        )
        positional = _FIELDN_PATTERN.fullmatch(configured or "")
        generated_slot = named_mqtt and positional
        better_label = (
            positional
            and configured_name not in aliases
            and any(label in aliases for label in labels.values())
        )
        if configured and not (wrong_sensor or generated_slot or better_label):
            value = self._safe_numeric(feed.get(configured))
            if value is not None:
                return value

        matches = {
            value
            for key, raw in feed.items()
            if labels.get(key, _field_name(key)) in aliases
            if (value := self._safe_numeric(raw)) is not None
        }
        if len(matches) == 1:
            return next(iter(matches))

        reason = "conflicting sensor values" if matches else "no usable matching field"
        warning = (device_id, attr, configured, reason)
        with self._warned_emqx_field_mapping_lock:
            if warning in self._warned_unresolved_fields:
                return None
            self._warned_unresolved_fields.add(warning)
        self._get_logger().warning(
            "Device %s: cannot resolve %s (configured as %r): %s",
            device_id,
            attr,
            configured,
            reason,
        )
        return None

    def _process_feed(self, feed, device):
        """
        Process a single feed entry

        Args:
            feed: Single feed entry from ThingSpeak
            device: Device object

        Returns:
            dict: Processed entry or None if invalid
        """
        processed = {}

        # Skip if no entry_id
        if not feed.get("entry_id"):
            return None

        # Map fields using field mappings
        for field, mapped_name in self.field_mappings.items():
            value = feed.get(field)
            if value is not None:
                # Convert to appropriate type
                processed[mapped_name] = self._convert_value(value)

        # Add timestamp
        created_at = feed.get("created_at")
        if created_at:
            try:
                processed["LCT"] = self._parse_timestamp(created_at)
            except (ValueError, TypeError):
                # Log the error but continue with raw timestamp
                processed["LCT"] = created_at

        # Add device metadata (location only)
        if device.latitude is not None:
            processed["Latitude"] = device.latitude

        if device.longitude is not None:
            processed["Longitude"] = device.longitude
        # Keep original entry_id for reference
        processed["entry_id"] = feed.get("entry_id")

        # Skip if no meaningful data
        if len(processed) < 2:
            return None

        return processed

    def _preprocess_evaratank(self, device_id, device, feeds, labels=None):
        """
        Preprocess EvaraTank specific data with temperature compensation and filtering

        Args:
            device: Device object with EvaraTank configuration
            feeds: List of feed entries from ThingSpeak

        Returns:
            list: Processed entries with level and temperature
        """
        processed_entries = []

        # Validate EvaraTank configuration
        if not device.tank_height:
            return processed_entries

        # Extract distance and temperature values from all feeds
        distance_values = []
        temp_values = []
        feed_entries = []

        for feed in feeds:
            if not feed.get("entry_id"):
                continue

            distance = self._sensor_value(
                device_id, device, feed, "distance_field", labels
            )
            temperature = self._sensor_value(
                device_id, device, feed, "temperature_field", labels
            )

            # Keep genuinely missing fields as None (not 0) — the filter
            # functions below already handle None correctly (skip it from
            # window math, propagate it through when nothing else in the
            # window is present), and downstream code decides per-field
            # whether to include Level/Temperature based on `is not None`.
            # Defaulting to 0 here previously made a missing temperature
            # look "present at 0°C" and triggered bogus compensation.
            distance_values.append(distance)
            temp_values.append(temperature)
            feed_entries.append(feed)

        if not feed_entries:
            return processed_entries

        # Apply filtering if configured. Uses a trailing window carried
        # across calls (see _apply_streaming_filter) instead of a window
        # confined to this call's own feeds, which would collapse to a
        # no-op whenever only one new reading arrives (the common case).
        if device.filtering_method in ("median", "average"):
            window = device.filter_window or 5
            filtered_distances = self._apply_streaming_filter(
                device_id, "distance", distance_values, window, device.filtering_method
            )
            filtered_temps = self._apply_streaming_filter(
                device_id, "temperature", temp_values, window, device.filtering_method
            )
        else:
            filtered_distances = distance_values
            filtered_temps = temp_values

        # Process each feed with filtered values
        for i, feed in enumerate(feed_entries):
            if i >= len(filtered_distances) or i >= len(filtered_temps):
                continue

            dist_val = filtered_distances[i]
            temp_val = filtered_temps[i]

            # Nothing usable reported this tick — don't emit an empty payload
            if dist_val is None and temp_val is None:
                continue

            processed = {
                "LCT": (
                    self._parse_timestamp(feed.get("created_at"))
                    if feed.get("created_at")
                    else None
                ),
                "entry_id": feed.get("entry_id"),
            }

            # Level computation requires distance
            if dist_val is not None:
                if temp_val is not None:
                    # Temp compensated distance
                    compensated_distance = self._apply_temperature_compensation(
                        dist_val, temp_val
                    )
                    level = device.tank_height - compensated_distance
                    processed["Level"] = round(level, 2)
                    processed["CompensatedDistance"] = round(compensated_distance, 2)
                else:
                    # Non compensated distance
                    level = device.tank_height - dist_val
                    processed["Level"] = round(level, 2)
                    processed["CompensatedDistance"] = round(dist_val, 2)

                processed["RawDistance"] = round(dist_val, 2)
                processed["TankHeight"] = device.tank_height

            if temp_val is not None:
                processed["Temperature"] = round(temp_val, 2)

            # Add location if available
            if device.latitude is not None:
                processed["Latitude"] = device.latitude
            if device.longitude is not None:
                processed["Longitude"] = device.longitude

            processed_entries.append(processed)

        return processed_entries

    def _preprocess_evaraflow(self, device_id, device, feeds, labels=None):
        """
        Preprocess EvaraFlow specific data with meter reading and flow rate

        Args:
            device: Device object with EvaraFlow configuration
            feeds: List of feed entries from ThingSpeak

        Returns:
            list: Processed entries with meter reading and flow rate
        """
        processed_entries = []

        # Extract meter reading and flow rate values from all feeds
        meter_values = []
        flow_rate_values = []
        feed_entries = []

        for feed in feeds:
            if not feed.get("entry_id"):
                continue

            meter_reading = self._sensor_value(
                device_id, device, feed, "meter_reading_field", labels
            )
            flow_rate = self._sensor_value(
                device_id, device, feed, "flow_rate_field", labels
            )

            # Keep missing fields as None — see _preprocess_evaratank for why.
            meter_values.append(meter_reading)
            flow_rate_values.append(flow_rate)
            feed_entries.append(feed)

        if not feed_entries:
            return processed_entries

        # Apply filtering if configured (trailing window across calls — see
        # _apply_streaming_filter).
        if device.filtering_method in ("median", "average"):
            window = device.filter_window or 5
            filtered_meters = self._apply_streaming_filter(
                device_id,
                "meter_reading",
                meter_values,
                window,
                device.filtering_method,
            )
            filtered_flows = self._apply_streaming_filter(
                device_id,
                "flow_rate",
                flow_rate_values,
                window,
                device.filtering_method,
            )
        else:
            filtered_meters = meter_values
            filtered_flows = flow_rate_values

        # Process each feed with filtered values (NO subtraction like EvaraTank)
        for i, feed in enumerate(feed_entries):
            if i >= len(filtered_meters) or i >= len(filtered_flows):
                continue

            meter_val = filtered_meters[i]
            flow_val = filtered_flows[i]

            # Nothing usable reported this tick — don't emit a fabricated
            # zero-consumption reading (was: {'MeterReading': None-omitted,
            # 'FlowRate': 0.0} sent to CTOP as if it were a real reading).
            if meter_val is None and flow_val is None:
                continue

            cache_key = (device_id, "meter_reading")
            named_mqtt = self._is_named_mqtt_feed(device, feed)
            if meter_val is not None:
                with self._last_cumulative_lock:
                    self._last_cumulative_value[cache_key] = meter_val
            elif flow_val is not None:
                # flow_rate arrived with no cumulative total this message
                # (firmware sends it less often, or as null on lighter
                # frames) — carry forward the last real reading instead of
                # dropping the field, so CTOP's required water_consumption
                # parameter is always present when there's a real reading
                # to send at all.
                if named_mqtt and any(
                    raw is not None
                    and _field_name(key)
                    in _SENSOR_NAMES["EvaraFlow"]["meter_reading_field"]
                    for key, raw in feed.items()
                ):
                    # The frame reports a total, but it could not be resolved.
                    # Carry forward only when a fresh total was absent.
                    continue
                with self._last_cumulative_lock:
                    meter_val = self._last_cumulative_value.get(cache_key)

            # Named MQTT frames must resolve a real flow reading. Wait for a
            # measured total before producing CTOP's required pair of fields.
            if named_mqtt and (flow_val is None or meter_val is None):
                continue

            processed = {
                "LCT": (
                    self._parse_timestamp(feed.get("created_at"))
                    if feed.get("created_at")
                    else None
                ),
                "entry_id": feed.get("entry_id"),
            }

            if meter_val is not None:
                processed["MeterReading"] = round(meter_val, 2)

            # Send 0 for flow rate if not received (but meter WAS received —
            # the both-missing case is already skipped above)
            if flow_val is not None:
                processed["FlowRate"] = round(flow_val, 2)
            else:
                processed["FlowRate"] = 0.0

            # Add location if available
            if device.latitude is not None:
                processed["Latitude"] = device.latitude
            if device.longitude is not None:
                processed["Longitude"] = device.longitude

            processed_entries.append(processed)

        return processed_entries

    def _preprocess_evaravalve(self, device_id, device, feeds, labels=None):
        """
        Preprocess EvaraValve specific data with flow rate and liters

        Args:
            device: Device object with EvaraValve configuration
            feeds: List of feed entries from ThingSpeak

        Returns:
            list: Processed entries with flow rate and liters
        """
        processed_entries = []

        # Extract flow rate and liters values from all feeds
        flow_rate_values = []
        liters_values = []
        feed_entries = []

        for feed in feeds:
            if not feed.get("entry_id"):
                continue

            flow_rate = self._sensor_value(
                device_id, device, feed, "flow_rate_field", labels
            )
            liters = self._sensor_value(device_id, device, feed, "liters_field", labels)

            # Keep missing fields as None — see _preprocess_evaratank for why.
            flow_rate_values.append(flow_rate)
            liters_values.append(liters)
            feed_entries.append(feed)

        if not feed_entries:
            return processed_entries

        # Apply filtering if configured (trailing window across calls — see
        # _apply_streaming_filter).
        if device.filtering_method in ("median", "average"):
            window = device.filter_window or 5
            filtered_flow_rates = self._apply_streaming_filter(
                device_id,
                "flow_rate",
                flow_rate_values,
                window,
                device.filtering_method,
            )
            filtered_liters = self._apply_streaming_filter(
                device_id, "liters", liters_values, window, device.filtering_method
            )
        else:
            filtered_flow_rates = flow_rate_values
            filtered_liters = liters_values

        # Process each feed with filtered values
        for i, feed in enumerate(feed_entries):
            if i >= len(filtered_flow_rates) or i >= len(filtered_liters):
                continue

            flow_val = filtered_flow_rates[i]
            liters_val = filtered_liters[i]

            # Nothing usable reported this tick — don't emit a fabricated reading
            if flow_val is None and liters_val is None:
                continue

            if self._is_named_mqtt_feed(device, feed) and (
                flow_val is None or liters_val is None
            ):
                continue

            processed = {
                "LCT": (
                    self._parse_timestamp(feed.get("created_at"))
                    if feed.get("created_at")
                    else None
                ),
                "entry_id": feed.get("entry_id"),
            }

            # Send 0 for flow rate if not received (liters WAS received —
            # the both-missing case is already skipped above)
            if flow_val is not None:
                processed["FlowRate"] = round(flow_val, 2)
            else:
                processed["FlowRate"] = 0.0

            if liters_val is not None:
                processed["Liters"] = round(liters_val, 2)

            # Add location if available
            if device.latitude is not None:
                processed["Latitude"] = device.latitude
            if device.longitude is not None:
                processed["Longitude"] = device.longitude

            processed_entries.append(processed)

        return processed_entries

    def _preprocess_evaradeep(self, device_id, device, feeds, labels=None):
        """
        Preprocess EvaraDeep specific data with distance in cm

        Args:
            device: Device object with EvaraDeep configuration
            feeds: List of feed entries from ThingSpeak

        Returns:
            list: Processed entries with distance in cm (no subtraction)
        """
        processed_entries = []

        # Extract distance values from all feeds
        distance_values = []
        feed_entries = []

        for feed in feeds:
            if not feed.get("entry_id"):
                continue

            distance = self._sensor_value(
                device_id, device, feed, "distance_field", labels
            )

            # Keep missing distance as None — see _preprocess_evaratank for why.
            distance_values.append(distance)
            feed_entries.append(feed)

        if not feed_entries:
            return processed_entries

        # Apply filtering if configured (trailing window across calls — see
        # _apply_streaming_filter).
        if device.filtering_method in ("median", "average"):
            window = device.filter_window or 5
            filtered_distances = self._apply_streaming_filter(
                device_id, "distance", distance_values, window, device.filtering_method
            )
        else:
            filtered_distances = distance_values

        # Process each feed with filtered values
        for i, feed in enumerate(feed_entries):
            if i >= len(filtered_distances):
                continue

            # Nothing usable reported this tick — don't emit a fabricated reading
            if filtered_distances[i] is None:
                continue

            processed = {
                "Distance": round(
                    filtered_distances[i], 2
                ),  # Distance in cm (raw, no subtraction)
                "LCT": (
                    self._parse_timestamp(feed.get("created_at"))
                    if feed.get("created_at")
                    else None
                ),
                "entry_id": feed.get("entry_id"),
            }

            # Add location if available
            if device.latitude is not None:
                processed["Latitude"] = device.latitude
            if device.longitude is not None:
                processed["Longitude"] = device.longitude

            processed_entries.append(processed)

        return processed_entries

    def _preprocess_evaratds(self, device_id, device, feeds, labels=None):
        """
        Preprocess EvaraTDS specific data with temperature and TDS in ppm

        Args:
            device: Device object with EvaraTDS configuration
            feeds: List of feed entries from ThingSpeak

        Returns:
            list: Processed entries with temperature and TDS in ppm
        """
        processed_entries = []

        # Extract temperature and TDS values from all feeds
        temperature_values = []
        tds_values = []
        feed_entries = []

        for feed in feeds:
            if not feed.get("entry_id"):
                continue

            temperature = self._sensor_value(
                device_id, device, feed, "temperature_field", labels
            )
            tds = self._sensor_value(device_id, device, feed, "tds_field", labels)

            # Keep missing fields as None — see _preprocess_evaratank for why.
            temperature_values.append(temperature)
            tds_values.append(tds)
            feed_entries.append(feed)

        if not feed_entries:
            return processed_entries

        # Apply filtering if configured (trailing window across calls — see
        # _apply_streaming_filter).
        if device.filtering_method in ("median", "average"):
            window = device.filter_window or 5
            filtered_temperatures = self._apply_streaming_filter(
                device_id,
                "temperature",
                temperature_values,
                window,
                device.filtering_method,
            )
            filtered_tds = self._apply_streaming_filter(
                device_id, "tds", tds_values, window, device.filtering_method
            )
        else:
            filtered_temperatures = temperature_values
            filtered_tds = tds_values

        # Process each feed with filtered values
        for i, feed in enumerate(feed_entries):
            if i >= len(filtered_temperatures) or i >= len(filtered_tds):
                continue

            temp_val = filtered_temperatures[i]
            tds_val = filtered_tds[i]

            # Nothing usable reported this tick — don't emit a fabricated reading
            if temp_val is None and tds_val is None:
                continue

            processed = {
                "LCT": (
                    self._parse_timestamp(feed.get("created_at"))
                    if feed.get("created_at")
                    else None
                ),
                "entry_id": feed.get("entry_id"),
            }

            if temp_val is not None:
                processed["Temperature"] = round(temp_val, 2)
            if tds_val is not None:
                processed["TDS"] = round(tds_val, 2)

            # Add location if available
            if device.latitude is not None:
                processed["Latitude"] = device.latitude
            if device.longitude is not None:
                processed["Longitude"] = device.longitude

            processed_entries.append(processed)

        return processed_entries

    def _apply_temperature_compensation(self, distance, temperature):
        """
        Apply temperature compensation to distance reading.

        Uses the speed-of-sound formula: v = 331.4 + 0.6 * T (m/s)
        Real distance = Sensor Distance × (Actual Speed / Reference Speed)

        Args:
            distance: Raw distance reading (cm)
            temperature: Temperature reading (°C)

        Returns:
            float: Compensated distance (cm)
        """
        # Bounds check: skip compensation for out-of-range temperatures
        if temperature < -40 or temperature > 85:
            logger = self._get_logger()
            logger.warning(
                f"Temperature {temperature}°C out of compensation range [-40, 85], returning raw distance."
            )
            return distance

        reference_temp = 25.0
        speed_factor = (331.4 + 0.6 * temperature) / (331.4 + 0.6 * reference_temp)

        return distance * speed_factor

    def _apply_median_filter(self, values, window):
        """
        Apply median filter to smooth out noise
        Correctly calculates median of window of N data points

        Args:
            values: List of values to filter
            window: Window size for median calculation (number of data points)

        Returns:
            list: Filtered values with same length as input
        """
        if not values:
            return []

        filtered = []

        # Validate window size
        if window < 1:
            window = 1
        if window > len(values):
            window = len(values)

        for i in range(len(values)):
            if values[i] is None:
                filtered.append(None)
                continue

            # Calculate window start and end indices
            start = max(0, i - window // 2)
            end = min(len(values), i + window // 2 + 1)

            # Extract window of values and filter out None
            window_values = sorted([v for v in values[start:end] if v is not None])
            n = len(window_values)

            if n == 0:
                filtered.append(None)
                continue

            filtered.append(self._median_of(window_values))

        return filtered

    def _apply_average_filter(self, values, window):
        """
        Apply average (mean) filter to smooth out noise
        Correctly calculates average of window of N data points

        Args:
            values: List of values to filter
            window: Window size for average calculation (number of data points)

        Returns:
            list: Filtered values with same length as input
        """
        if not values:
            return []

        filtered = []

        # Validate window size
        if window < 1:
            window = 1
        if window > len(values):
            window = len(values)

        for i in range(len(values)):
            if values[i] is None:
                filtered.append(None)
                continue

            # Calculate window start and end indices
            start = max(0, i - window // 2)
            end = min(len(values), i + window // 2 + 1)

            # Extract window of values and filter out None
            window_values = [v for v in values[start:end] if v is not None]
            n = len(window_values)

            if n == 0:
                filtered.append(None)
                continue

            filtered.append(self._average_of(window_values))

        return filtered

    def _median_of(self, values):
        """Median of a non-empty list of numbers."""
        sorted_vals = sorted(values)
        n = len(sorted_vals)
        if n % 2 == 1:
            return sorted_vals[n // 2]
        return (sorted_vals[n // 2 - 1] + sorted_vals[n // 2]) / 2

    def _average_of(self, values):
        """Arithmetic mean of a non-empty list of numbers."""
        return sum(values) / len(values)

    def _apply_streaming_filter(
        self, device_id, field_key, new_values, window, method, *, entry_ids=None
    ):
        """
        Trailing-window median/average filter with state carried across
        calls in self._filter_history, keyed by (device_id, field_key).

        _apply_median_filter/_apply_average_filter above compute a centered
        window purely from the values passed to a single call — correct for
        a batch of historical feeds, but a no-op whenever a call only has
        one new reading (window collapses to 1), which is the normal case
        for both ThingSpeak (results=1 per fetch) and EMQX (~1 buffered
        message per instant-trigger). This filters each new value against
        up to `window` of its own most recent history instead, so the
        configured filter actually smooths consecutive readings across
        polls.

        Args:
            device_id: device identifier — part of the history key
            field_key: name of the field this history belongs to (e.g.
                'distance') — only needs to be unique within one device
            new_values: values from this call, in chronological order (may
                contain None for a missing reading)
            window: configured filter window size
            method: 'median' or 'average'
            entry_ids: Optional reading IDs so retries reuse the original filtered value.

        Returns:
            list: filtered values, same length/order as new_values
        """
        window = max(1, min(window, self._MAX_FILTER_HISTORY))
        key = (str(device_id), field_key)
        filtered = []

        with self._filter_history_lock:
            history = self._filter_history.setdefault(
                key, deque(maxlen=self._MAX_FILTER_HISTORY)
            )
            entries = (
                self._filtered_entries.setdefault(key, {})
                if entry_ids is not None
                else None
            )

            for index, value in enumerate(new_values):
                if value is None:
                    # Don't let a missing reading dilute the history with a
                    # fabricated value — just pass the gap through.
                    filtered.append(None)
                    continue

                if entries is not None and entry_ids[index] in entries:
                    filtered.append(entries[entry_ids[index]])
                    continue

                history.append(value)
                window_values = list(history)[-window:]

                if method == "median":
                    filtered.append(self._median_of(window_values))
                else:
                    filtered.append(self._average_of(window_values))

                if entries is not None:
                    entries[entry_ids[index]] = filtered[-1]
                    if len(entries) > self._MAX_FILTER_HISTORY:
                        del entries[next(iter(entries))]

        return filtered

    def _convert_value(self, value):
        """Convert string value to appropriate type (float, int, or string).
        Returns the original string if it cannot be parsed as a number."""
        if value is None:
            return None

        if isinstance(value, (int, float)):
            return value

        val_str = str(value).strip()
        if not val_str:
            return None

        # Try int first (more specific)
        try:
            if "." not in val_str:
                return int(val_str)
        except (ValueError, TypeError):
            pass

        # Try float
        try:
            return float(val_str)
        except (ValueError, TypeError):
            pass

        return val_str

    def _safe_numeric(self, value):
        """Convert value to a numeric type (int or float). Returns None for non-numeric values.
        Use this instead of _convert_value when the result will be used in math operations.
        """
        result = self._convert_value(value)
        if type(result) is int or (isinstance(result, float) and math.isfinite(result)):
            return result
        return None

    def _parse_timestamp(self, timestamp_str):
        """Parse ThingSpeak timestamp to ISO format"""
        # ThingSpeak format: 2026-04-28T12:00:00Z
        try:
            dt = datetime.fromisoformat(timestamp_str.replace("Z", "+00:00"))
            return dt.isoformat()
        except (ValueError, TypeError):
            # Return original if parsing fails
            return timestamp_str

    def transform_to_ctop_format(self, device_id, processed_data, device_data=None):
        """
        Transform processed data to CTOP-compatible format

        Args:
            device_id: ID of the device
            processed_data: List of processed entries
            device_data: Optional device dictionary (for Firestore mode)

        Returns:
            list: Transformed data in CTOP format
        """
        if device_data:
            from models.dataclass_models import DeviceModel

            device = DeviceModel.from_dict(device_data)
        else:
            device = db.session.get(Device, device_id)

        if not device:
            return []

        if device.device_type == "Other":
            return [entry["CTOPFields"] for entry in processed_data]

        known_device_types = {
            "EvaraTank",
            "EvaraFlow",
            "EvaraValve",
            "EvaraDeep",
            "EvaraTDS",
        }
        if device.device_type not in known_device_types:
            # Matches the equivalent warning in preprocess_data() for the
            # same condition — previously this silently produced an empty
            # {} payload per entry, sent to CTOP with nothing surfaced
            # anywhere explaining why.
            self._get_logger().warning(
                f"Unknown device_type '{device.device_type}' for device {device_id} — "
                f"transform_to_ctop_format() will emit empty payloads."
            )

        transformed = []
        # Internal field -> CTOP JSON key, with any Settings → CTOP
        # Parameter Mapping override already merged in (defaults to exactly
        # DEFAULT_CTOP_FIELD_MAP's names if nothing's been overridden).
        # Looked up once per call, not per entry — this function is called
        # once per fetch tick with usually 1 entry, so the difference is
        # negligible either way, but there's no reason to re-lock/re-merge
        # per entry.
        #
        # Iterating type_map.items() generically (instead of a per-device-
        # type if/elif hardcoding the same internal field names a second
        # time) means DEFAULT_CTOP_FIELD_MAP is the only place a device
        # type's outbound fields are listed — adding/removing a field
        # there is the whole change, with no second branch to forget to
        # update in sync. An unknown device_type's type_map is {} (nothing
        # in DEFAULT_CTOP_FIELD_MAP for it), so the loop naturally produces
        # an empty payload, matching the warning logged above.
        type_map = get_ctop_field_map().get(device.device_type, {})

        for entry in processed_data:
            ctop_payload = {}
            for internal_field, ctop_key in type_map.items():
                if entry.get(internal_field) is not None:
                    ctop_payload[ctop_key] = entry.get(internal_field)

            # Force every outbound value to a real float. A whole-number
            # ThingSpeak reading like "20" survives _convert_value() as a
            # Python int (no decimal point to trigger the float branch),
            # and round(int, 2) stays an int too — so without this, a
            # payload like {"temperature": 20} goes out as a JSON integer.
            # Confirmed live against dev-ctop.iiit.ac.in: it validates
            # types strictly and rejects an int with "Wrong data type for
            # water_level. Expected float but got <class 'int'>" — a real,
            # payload-dependent 400 that only shows up when a reading
            # happens to be a whole number.
            ctop_payload = {k: float(v) for k, v in ctop_payload.items()}

            # Only essential sensor fields are sent to CTOP
            # No timestamp, latitude, longitude - matching user's exact requirement
            transformed.append(ctop_payload)

        return transformed

    def store_processed_data(
        self, device_id, raw_data, processed_data, transformed_data, device_data=None
    ):
        """
        Store processed data in database (optional).
        In Firestore mode, storage is handled by the local device store — skip SQLite writes.

        Args:
            device_id: ID of the device
            raw_data: Original ThingSpeak data
            processed_data: Preprocessed data
            transformed_data: CTOP-transformed data
            device_data: Optional device dictionary (for Firestore mode)
        """
        logger = self._get_logger()

        if device_data:
            # Firestore mode: processed data tracking is handled by local_device_store
            # (entry_id updates, stats). No SQLite storage needed.
            logger.debug(
                f"[Firestore mode] Skipping SQLite storage for device {device_id}"
            )
            return

        device = db.session.get(Device, device_id)
        if not device:
            return

        try:
            # Map feeds by entry_id for accurate storage
            feeds_by_id = {
                str(f.get("entry_id")): f
                for f in raw_data.get("feeds", [])
                if f.get("entry_id")
            }

            for i, entry in enumerate(processed_data):
                entry_id = str(entry.get("entry_id"))
                raw_feed = feeds_by_id.get(entry_id)

                processed = ProcessedData(
                    device_id=device_id,
                    thingspeak_entry_id=entry_id,
                    thingspeak_timestamp=(
                        datetime.fromisoformat(entry.get("LCT"))
                        if entry.get("LCT")
                        else None
                    ),
                    raw_data=json.dumps(raw_feed) if raw_feed else None,
                    processed_data=json.dumps(entry),
                    transformed_data=(
                        json.dumps(transformed_data[i])
                        if i < len(transformed_data)
                        else None
                    ),
                    processing_status="processed",
                )
                db.session.add(processed)

            db.session.commit()

        except Exception as e:
            if db.session:
                db.session.rollback()
            logger.error(
                f"Error storing processed data for device {device_id}: {str(e)}"
            )

    def _log_preprocess(self, device, processed_count, skipped_count, error):
        """Log preprocessing attempt locally"""
        logger = self._get_logger()
        device_id = str(getattr(device, "id", "unknown"))

        if error is None:
            logger.info(
                f"PREPROCESS [Device {device_id}]: Processed {processed_count} entries, skipped {skipped_count}."
            )
        else:
            logger.error(f"PREPROCESS ERROR [Device {device_id}]: {error}")

    def _get_logger(self):
        """Get logger instance"""
        import logging

        return logging.getLogger(__name__)
