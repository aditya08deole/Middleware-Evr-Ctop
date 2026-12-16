"""Read-only telemetry monitoring and conservative dashboard status."""

import json
import logging
import hashlib
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

logger = logging.getLogger(__name__)
STALE_SECONDS = 30 * 60
CHECK_MAX_AGE = 3 * 60


def _timestamp(value):
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def scheduler_status(device, now=None):
    """Use only recent scheduler observations; failures are not device outages."""
    now = time.time() if now is None else now
    if device.get("is_active") is False:
        return "disabled"
    check = device.get("source_check")
    if check:
        checked = _timestamp(check.get("checked"))
        if (
            not check.get("available")
            or checked is None
            or not -60 <= now - checked <= CHECK_MAX_AGE
        ):
            return "unknown"
        reading = _timestamp(check.get("reading"))
        if reading is None and device.get("data_source") == "emqx":
            reading = _timestamp(check.get("since"))
        if reading is None:
            return "online"
        if reading > now + 60:
            return "unknown"
        return "online" if now - reading <= STALE_SECONDS else "offline"
    checked = _timestamp(device.get("last_sync_time"))
    reading = _timestamp(device.get("last_reading_time"))
    if checked is None or not -60 <= now - checked <= CHECK_MAX_AGE:
        return "unknown"
    if str(device.get("last_status") or "").lower() in (
        "error",
        "failed",
    ) or device.get("last_error"):
        return "unknown"
    if reading is None or reading > now + 60:
        return "unknown"
    if now - reading <= STALE_SECONDS:
        return "online"
    return (
        "offline"
        if str(device.get("last_status") or "").lower() == "inactive"
        else "unknown"
    )


class PreviewTelemetryMonitor:
    """Observe feeds without publishing, processing, or changing device state."""

    def __init__(self, get_devices, history_path=None):
        self.get_devices = get_devices
        self.lock = threading.Lock()
        self.observations = {}
        self.failures = {}
        self.clients = {}
        self.configurations = {}
        self.retry_after = {}
        self.client_token = uuid.uuid4().hex[:12]
        self.history_path = (
            Path(history_path)
            if history_path
            else Path(__file__).resolve().parent.parent
            / "instance"
            / "preview_telemetry.json"
        )
        try:
            with self.history_path.open(encoding="utf-8") as handle:
                self.history = json.load(handle)
            if not isinstance(self.history, dict):
                self.history = {}
        except (OSError, ValueError):
            self.history = {}

    @staticmethod
    def _fingerprint(device):
        # Invalidate cached observations if the broker or topic changes.
        fields = (
            "emqx_broker_url",
            "emqx_port",
            "emqx_topic",
            "emqx_transport",
            "emqx_ws_path",
            "emqx_use_tls",
            "emqx_username",
            "emqx_password",
            "emqx_ca_cert_path",
            "emqx_tls_insecure",
            "emqx_qos",
        )
        config = json.dumps(
            [device.get(field) for field in fields], separators=(",", ":"), default=str
        )
        return hashlib.sha256(config.encode("utf-8")).hexdigest()

    def _save_history(self):
        """Called under the monitor lock; history contains timestamps, never payloads."""
        try:
            self.history_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.history_path.with_name(
                f"{self.history_path.name}.{self.client_token}.tmp"
            )
            with tmp.open("w", encoding="utf-8") as handle:
                json.dump(self.history, handle)
            os.replace(tmp, self.history_path)
        except OSError:
            logger.warning("Could not persist preview telemetry timestamps")

    def start(self):
        threading.Thread(
            target=self._run, daemon=True, name="preview-telemetry"
        ).start()

    def _run(self):
        while True:
            try:
                devices = self.get_devices(active_only=False)
                active = {
                    str(d["id"])
                    for d in devices
                    if d.get("is_active", True) and d.get("data_source") == "emqx"
                }
                for removed in set(self.clients) - active:
                    self._stop_client(removed)
                with ThreadPoolExecutor(max_workers=8) as pool:
                    list(pool.map(self._check, devices))
            except Exception:
                logger.exception("Unable to refresh preview telemetry")
            time.sleep(60)

    def _check(self, device):
        if device.get("is_active") is False:
            return
        did = str(device["id"])
        if device.get("data_source") == "emqx":
            self._subscribe(did, device)
            return
        try:
            from utils.encryption import get_encryption_service
            from config import Config

            key = device.get("api_key")
            if key:
                key = get_encryption_service().decrypt(key)
            url = f"{Config.THINGSPEAK_BASE_URL}/channels/{device['channel_id']}/feeds.json"
            response = requests.get(
                url,
                headers={"THINGSPEAKAPIKEY": key} if key else {},
                params={"results": 1},
                timeout=12,
            )
            response.raise_for_status()
            feeds = response.json().get("feeds") or []
            reading = _timestamp(feeds[-1].get("created_at")) if feeds else None
            with self.lock:
                self.observations[did] = {
                    "checked": time.time(),
                    "reading": reading,
                    "has_feed": bool(feeds),
                    "source": "thingspeak",
                }
                self.failures.pop(did, None)
        except Exception:
            with self.lock:
                self.observations.pop(did, None)
                self.failures[did] = "Could not check the ThingSpeak feed."

    def _stop_client(self, did):
        client = self.clients.pop(did, None)
        if client:
            client.disconnect()
            client.loop_stop()
        with self.lock:
            self.observations.pop(did, None)
            self.failures.pop(did, None)
            self.retry_after.pop(did, None)

    def _subscribe(self, did, device):
        fingerprint = self._fingerprint(device)
        if did in self.clients:
            with self.lock:
                retry = self.retry_after.get(did)
            if self.configurations.get(did) == fingerprint and (
                retry is None or time.monotonic() < retry
            ):
                return
            self._stop_client(did)
        try:
            import paho.mqtt.client as mqtt
            import ssl
            from utils.encryption import get_encryption_service

            host, topic = device.get("emqx_broker_url"), device.get("emqx_topic")
            if not host or not topic:
                with self.lock:
                    self.failures[did] = "MQTT broker or topic is not configured."
                return
            self.configurations[did] = fingerprint
            transport = device.get("emqx_transport") or "tcp"
            client = mqtt.Client(
                callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                client_id=f"preview-{self.client_token}-{did}",
                clean_session=True,
                transport=transport,
            )
            if transport == "websockets":
                client.ws_set_options(path=device.get("emqx_ws_path") or "/mqtt")
            password = device.get("emqx_password")
            if password:
                password = get_encryption_service().decrypt(password)
            if device.get("emqx_username"):
                client.username_pw_set(device["emqx_username"], password)
            if device.get("emqx_use_tls"):
                insecure = device.get("emqx_tls_insecure", False)
                client.tls_set(
                    ca_certs=device.get("emqx_ca_cert_path") or None,
                    cert_reqs=ssl.CERT_NONE if insecure else ssl.CERT_REQUIRED,
                )
                if insecure:
                    client.tls_insecure_set(True)

            def on_connect(c, userdata, flags, reason, properties):
                if not reason.is_failure:
                    c.subscribe(topic, qos=int(device.get("emqx_qos") or 0))
                else:
                    logger.warning(
                        "Preview MQTT connection rejected for %s: %s", did, reason
                    )
                    with self.lock:
                        self.retry_after[did] = time.monotonic() + 60
                        self.failures[did] = (
                            "MQTT broker rejected the connection; check credentials and access."
                        )
                    c.disconnect()

            def on_subscribe(c, userdata, mid, reasons, properties):
                if all(not reason.is_failure for reason in reasons):
                    with self.lock:
                        previous = self.history.get(did) or {}
                        reading = (
                            previous.get("reading")
                            if previous.get("fingerprint") == fingerprint
                            else None
                        )
                        if (
                            not isinstance(reading, (int, float))
                            or reading > time.time()
                        ):
                            reading = None
                        reported_offline = None
                        if str(device.get("last_status") or "").lower() == "inactive":
                            reported_offline = _timestamp(device.get("last_sync_time"))
                            if (
                                reported_offline is not None
                                and reported_offline > time.time()
                            ):
                                reported_offline = None
                            if (
                                reading is not None
                                and reported_offline is not None
                                and reading > reported_offline
                            ):
                                reported_offline = None
                            if reading is None:
                                reading = _timestamp(device.get("last_reading_time"))
                            if reading is None and reported_offline is not None:
                                try:
                                    entry_time = int(
                                        device.get("last_processed_entry_id")
                                    )
                                    if 946684800 <= entry_time <= reported_offline + 60:
                                        reading = entry_time
                                except (TypeError, ValueError, OverflowError):
                                    pass
                        self.observations[did] = {
                            "source": "mqtt",
                            "connected": True,
                            "subscribed": time.time(),
                            "reading": reading,
                            "reported_offline": reported_offline,
                        }
                        self.failures.pop(did, None)
                        self.retry_after.pop(did, None)
                    logger.info("Preview MQTT monitor subscribed for %s", did)
                else:
                    logger.warning("Preview MQTT subscription rejected for %s", did)
                    with self.lock:
                        self.observations.pop(did, None)
                        self.retry_after[did] = time.monotonic() + 60
                        self.failures[did] = (
                            "MQTT broker rejected the topic subscription."
                        )

            def on_message(c, userdata, message):
                if message.retain:
                    return
                try:
                    data = json.loads(message.payload)
                    if not isinstance(data, dict):
                        return
                except (ValueError, UnicodeDecodeError):
                    return
                with self.lock:
                    if did in self.observations and self.observations[did].get(
                        "connected"
                    ):
                        reading = time.time()
                        self.observations[did]["reading"] = reading
                        self.observations[did]["reported_offline"] = None
                        self.history[did] = {
                            "reading": reading,
                            "fingerprint": fingerprint,
                        }
                        self._save_history()

            def on_disconnect(c, userdata, flags, reason, properties):
                with self.lock:
                    if did in self.observations:
                        self.observations[did]["connected"] = False
                    self.failures.setdefault(
                        did, "MQTT monitor is disconnected or connecting."
                    )

            client.on_connect, client.on_subscribe = on_connect, on_subscribe
            client.on_message, client.on_disconnect = on_message, on_disconnect
            client.enable_logger(logger)
            client.connect_async(host, int(device.get("emqx_port") or 1883), 60)
            self.clients[did] = client
            client.loop_start()
        except Exception as exc:
            logger.warning(
                "Preview MQTT monitor could not start for %s: %s",
                did,
                type(exc).__name__,
            )
            with self.lock:
                self.failures[did] = (
                    "Could not start the MQTT monitor; check connection settings."
                )

    def reason(self, device):
        """A short explanation without broker credentials or sensitive errors."""
        status = self.status(device)
        if status == "disabled":
            return ""
        did = str(device["id"])
        with self.lock:
            obs = dict(self.observations.get(did) or {})
            failure = self.failures.get(did)
        if status == "unknown" and failure:
            return failure
        if obs.get("source") == "mqtt":
            if status == "offline":
                if obs.get("reported_offline"):
                    return "Last reported offline; waiting for a new device reading."
                return "No device messages received for 30 minutes."
            if status == "online":
                reading = obs.get("reading")
                if reading is None or time.time() - reading > STALE_SECONDS:
                    return "Broker connected; waiting for a device reading."
                return ""
            return "MQTT monitor is disconnected or connecting."
        if obs.get("source") == "thingspeak":
            if status == "offline":
                return "Last ThingSpeak reading is older than 30 minutes."
            if status == "online" and not obs.get("has_feed", True):
                return "ThingSpeak connected; waiting for a device reading."
            return (
                "ThingSpeak reading could not be verified."
                if status == "unknown"
                else ""
            )
        if device.get("data_source") == "emqx":
            return "MQTT monitor is connecting or waiting for a subscription."
        return "Waiting for a ThingSpeak check."

    def last_reading(self, device):
        with self.lock:
            reading = (self.observations.get(str(device["id"])) or {}).get("reading")
        if isinstance(reading, (int, float)):
            try:
                return datetime.fromtimestamp(reading, timezone.utc).isoformat()
            except (ValueError, OverflowError, OSError):
                pass
        return None

    def offline_reported_at(self, device):
        with self.lock:
            reported = (self.observations.get(str(device["id"])) or {}).get(
                "reported_offline"
            )
        if isinstance(reported, (int, float)):
            try:
                return datetime.fromtimestamp(reported, timezone.utc).isoformat()
            except (ValueError, OverflowError, OSError):
                pass
        return None

    def status(self, device, now=None):
        now = time.time() if now is None else now
        if device.get("is_active") is False:
            return "disabled"
        with self.lock:
            obs = dict(self.observations.get(str(device["id"])) or {})
        if not obs:
            return "unknown"
        if obs.get("source") == "mqtt" and obs.get("connected") is False:
            return "unknown"
        reading = obs.get("reading")
        if obs["source"] == "thingspeak":
            if now - obs["checked"] > CHECK_MAX_AGE or (
                reading is not None and reading > now + 60
            ):
                return "unknown"
            if reading is None:
                return "unknown" if obs.get("has_feed", True) else "online"
            return "online" if now - reading <= STALE_SECONDS else "offline"
        if obs.get("reported_offline"):
            return "offline"
        if reading is not None and 0 <= now - reading <= STALE_SECONDS:
            return "online"
        return "offline" if now - obs["subscribed"] > STALE_SECONDS else "online"
