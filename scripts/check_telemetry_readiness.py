#!/usr/bin/env python3
"""Wait until the dashboard can verify telemetry for at least one device."""

from collections import Counter
import json
import os
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import urlopen


URL = os.environ.get("TELEMETRY_STATUS_URL", "http://127.0.0.1:8090/api/local-logs")
HEALTH_URL = os.environ.get("HEALTH_URL") or urljoin(URL, "/health")
TIMEOUT_SECONDS = max(0, int(os.environ.get("TELEMETRY_READY_TIMEOUT", "180")))
POLL_SECONDS = max(1, int(os.environ.get("TELEMETRY_READY_POLL_SECONDS", "5")))
REQUEST_TIMEOUT_SECONDS = 10


def is_enabled(device):
    value = device.get("is_active", True)
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() not in {"false", "0", "no", "disabled"}
    return bool(value)


def fetch_devices():
    """Fetch dashboard statuses without logging response data or credentials."""
    with urlopen(URL, timeout=REQUEST_TIMEOUT_SECONDS) as response:
        payload = json.load(response)
    if not payload.get("success"):
        raise ValueError("dashboard status endpoint reported failure")
    devices = payload.get("stats", {}).get("active_devices_list")
    if not isinstance(devices, list):
        raise ValueError("dashboard response did not include a device list")
    return devices


def fetch_worker_role():
    with urlopen(HEALTH_URL, timeout=REQUEST_TIMEOUT_SECONDS) as response:
        health = json.load(response)
    if health.get("status") != "healthy":
        return "unavailable"
    return health.get("scheduler") or "unavailable"


def main():
    deadline = time.monotonic() + TIMEOUT_SECONDS
    last_problem = "dashboard status is not available yet"
    last_report = 0.0

    while True:
        try:
            role = fetch_worker_role()
            if role not in ("running", "standby"):
                raise ValueError(
                    f"worker is {role}; active or verified standby required"
                )
            all_devices = fetch_devices()
            devices = [device for device in all_devices if is_enabled(device)]
            if not all_devices:
                last_problem = (
                    "dashboard returned no devices; startup sync may be incomplete"
                )
            elif not devices:
                print(
                    "No enabled devices are configured; telemetry gate is not applicable."
                )
                return 0
            elif role == "standby":
                print(
                    "Telemetry readiness passed: another fleet worker owns the live lease."
                )
                return 0
            else:
                counts = Counter(
                    str(device.get("telemetry_status") or "unknown").lower()
                    for device in devices
                )
                known = counts["online"] + counts["offline"]
                if known:
                    print(
                        "Telemetry readiness passed: "
                        f"{known}/{len(devices)} enabled devices have verified status "
                        f"({counts['online']} online, {counts['offline']} offline, "
                        f"{counts['unknown']} unknown)."
                    )
                    return 0

                reasons = Counter(
                    str(device.get("telemetry_reason") or "no verified source check")
                    for device in devices
                )
                summary = "; ".join(
                    f"{count} device(s): {reason}"
                    for reason, count in reasons.most_common(3)
                )
                last_problem = (
                    f"all {len(devices)} enabled devices remain unverified ({summary})"
                )
        except (
            HTTPError,
            URLError,
            TimeoutError,
            OSError,
        ) as exc:
            last_problem = (
                f"dashboard telemetry status unavailable ({type(exc).__name__})"
            )
        except json.JSONDecodeError:
            last_problem = "dashboard returned invalid JSON"
        except ValueError as exc:
            last_problem = str(exc)

        now = time.monotonic()
        if now >= deadline:
            print(
                "Telemetry readiness failed: "
                f"{last_problem}. The release must not be marked stable.",
                file=sys.stderr,
            )
            return 1
        if now - last_report >= 30:
            print(f"Waiting for telemetry readiness: {last_problem}.")
            last_report = now
        time.sleep(min(POLL_SECONDS, max(0, deadline - now)))


if __name__ == "__main__":
    raise SystemExit(main())
