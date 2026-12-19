from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
from datetime import datetime, timezone
import atexit
import logging
import os
import re
import threading
from firebase.firestore_service import FirestoreService
from utils.firestore_worker_lease import FirestoreWorkerLease
from services import ThingSpeakService, PreprocessService, CTOPService, EMQXService
from utils.reading_history import reading_history_store
from utils.local_device_store import local_device_store
from config import Config
import concurrent.futures

# A device is considered INACTIVE if its latest data point is older than this
STALENESS_THRESHOLD_MINUTES = 30

# CTOP delivery health tracking (see process_device() Step 5). A device that
# fails to deliver to CTOP CTOP_ATTENTION_THRESHOLD times in a row is
# flagged needs_attention so it's visible in the UI instead of only in
# logs. Once failures pile up further, backoff kicks in so a dead/
# misconfigured CTOP endpoint isn't hammered every 15-second tick forever —
# a handful of failures could just be a transient blip, so backoff only
# engages once failures have genuinely piled up.
CTOP_ATTENTION_THRESHOLD = 5
CTOP_BACKOFF_LEVEL_1 = 5
CTOP_BACKOFF_LEVEL_1_SECONDS = 60
CTOP_BACKOFF_LEVEL_2 = 20
CTOP_BACKOFF_LEVEL_2_SECONDS = 300


def _is_permanent_ctop_failure(error_message):
    """True when the last CTOP error was a non-retriable 4xx response —
    the same rule ctop_service.py's own internal retry loop already uses
    to stop burning attempts on a single send. Used below to decide
    whether an EMQX message that can never succeed should be dropped
    (confirm_consumed) instead of rolled back forever.

    Rolling back unconditionally on ANY failure (the previous behavior)
    turns a single permanently-malformed reading into a head-of-line
    block: EMQX's buffer always re-fetches the OLDEST pending message, so
    if that exact message keeps failing with the exact same error, every
    later (possibly perfectly valid) message queued behind it never gets
    a chance to be sent — confirmed live against EVT-EF-002, which got
    stuck retrying one reading missing a required CTOP field for minutes
    while newer readings piled up behind it. A transient failure (5xx,
    timeout, connection error, 429) still rolls back as before, since
    retrying the identical payload later can legitimately succeed.
    """
    if not error_message:
        return False
    match = re.match(r"HTTP (\d{3})", str(error_message))
    if not match:
        return False
    code = int(match.group(1))
    return 400 <= code < 500 and code not in (408, 429)


def _ctop_backoff_seconds(consecutive_failures):
    """Seconds to wait between CTOP send attempts for a device with this
    many consecutive failures. 0 means no backoff — retry every tick."""
    if consecutive_failures >= CTOP_BACKOFF_LEVEL_2:
        return CTOP_BACKOFF_LEVEL_2_SECONDS
    if consecutive_failures >= CTOP_BACKOFF_LEVEL_1:
        return CTOP_BACKOFF_LEVEL_1_SECONDS
    return 0


# Per-device locks so an EMQX instant-trigger (fired the moment an MQTT message
# arrives) can never run process_device() concurrently with the periodic
# scheduled tick for the same device — both call process_device_safe().
_device_locks = {}
_device_locks_guard = threading.Lock()

# Initialize scheduler
scheduler = BackgroundScheduler()

# Initialize services
firestore_service = FirestoreService()
thingspeak_service = ThingSpeakService()
preprocess_service = PreprocessService()
ctop_service = CTOPService()
emqx_service = EMQXService()

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# NOTE [Thread Safety]: thingspeak_service, preprocess_service, ctop_service, and
# emqx_service are module-level singletons shared across ThreadPoolExecutor workers.
# requests.Session is thread-safe. PreprocessService is stateless (no shared mutable state).
# EMQXService uses explicit locks for buffer/client access. Do NOT add mutable shared
# state to these services without adding appropriate locks.


def process_device(device_id, device_data):
    """
    Process a single device: fetch, preprocess, transform, and send

    Args:
        device_id: ID of the device to process
        device_data: Device data dictionary
    """
    if not device_data:
        logger.error(f"Device {device_id} not found")
        return

    if not device_data.get("is_active", True):
        logger.info(
            f"Device {device_data.get('name')} (ID: {device_id}) is inactive, skipping"
        )
        return

    logger.info(f"Processing device: {device_data.get('name')} (ID: {device_id})")

    try:
        # Step 1: Fetch data — route by data source platform
        data_source = device_data.get("data_source", "thingspeak")

        if data_source == "emqx":
            success, raw_data, error = emqx_service.fetch_data(device_id, device_data)
        else:
            success, raw_data, error = thingspeak_service.fetch_data(
                device_id, device_data
            )

        source_available = success and (
            data_source != "emqx" or emqx_service.is_subscribed(device_id)
        )
        source_feeds = (raw_data or {}).get("feeds") or []
        observed_time = (raw_data or {}).get("latest_reading_time")
        if source_feeds and not observed_time:
            observed_time = source_feeds[-1].get("created_at")
        local_device_store.record_source_check(
            device_id, source_available, observed_time
        )

        if not success:
            logger.error(
                f"Failed to fetch data for device {device_data.get('name')}: {error}"
            )
            # Rollback EMQX buffer if applicable (fetch returned an error after draining)
            if data_source == "emqx":
                emqx_service.rollback_fetch(device_id)
            local_device_store.update_device_fields(
                device_id,
                {
                    "last_status": "error",
                    "last_error": error,
                    "last_sync_time": datetime.utcnow().isoformat(),
                },
            )
            local_device_store.increment_device_stats(
                device_id, fetch_success=False, send_success=False
            )
            return

        # ── 30-MINUTE STALENESS GUARD ──────────────────────────────────────────
        # Determine the timestamp of the latest data point from the feed.
        # If it's older than STALENESS_THRESHOLD_MINUTES, mark the device INACTIVE
        # and skip all further processing (no CTOP send for stale data).
        feeds = raw_data.get("feeds", []) if raw_data else []
        latest_reading_time = None
        if feeds:
            # ThingSpeak/EMQX feeds have a 'created_at' field (ISO 8601 UTC)
            last_feed = feeds[-1]  # feeds are chronological, last is newest
            ts_str = last_feed.get("created_at")
            if ts_str:
                try:
                    latest_reading_time = datetime.fromisoformat(
                        ts_str.replace("Z", "+00:00")
                    )
                except (ValueError, AttributeError):
                    latest_reading_time = None

        now_utc = datetime.now(timezone.utc)
        if latest_reading_time:
            if latest_reading_time.tzinfo is None:
                latest_reading_time = latest_reading_time.replace(tzinfo=timezone.utc)
            age_minutes = (now_utc - latest_reading_time).total_seconds() / 60
            logger.info(
                f"Fetched fresh data for device {device_data.get('name')} (reading time: {latest_reading_time.isoformat()})"
            )
            if age_minutes > STALENESS_THRESHOLD_MINUTES:
                if data_source == "emqx":
                    emqx_service.confirm_consumed(device_id)
                logger.info(
                    f"Device {device_data.get('name')} data is stale ({age_minutes:.1f} min old > {STALENESS_THRESHOLD_MINUTES} min). "
                    f"Marking INACTIVE."
                )
                local_device_store.update_device_fields(
                    device_id,
                    {
                        "last_status": "inactive",
                        "last_error": None,
                        "last_reading_time": latest_reading_time.isoformat(),
                        "last_sync_time": now_utc.isoformat(),
                    },
                )
                return
        else:
            # No feed came back on THIS poll — this happens on nearly every tick
            # for BOTH platforms once the current reading has already been seen:
            #   - ThingSpeak: fetch_data() does not re-filter by entry_id anymore
            #     (see thingspeak_service.py), so an empty response here means
            #     ThingSpeak genuinely has zero feeds on the channel.
            #   - EMQX: fetch_data() returns feeds=[] whenever no MQTT message
            #     landed in the buffer since the last poll — normal, not stale.
            # EMQX-specific fast path: if our subscriber client isn't even
            # connected to the broker right now (bad credentials, network
            # drop, broker restart), that's a much stronger and more
            # immediate signal than "no message arrived this tick" — don't
            # wait out the up-to-30-minute staleness fallback below to
            # infer the same thing indirectly from a message gap.
            if data_source == "emqx" and not emqx_service.is_connected(device_id):
                logger.warning(
                    f"Device {device_data.get('name')}: EMQX client not connected to broker "
                    f"— marking inactive immediately instead of waiting for staleness."
                )
                local_device_store.update_device_fields(
                    device_id,
                    {
                        "last_status": "inactive",
                        "last_error": "MQTT client is not connected to the broker",
                        "last_sync_time": now_utc.isoformat(),
                    },
                )
                return

            # Fall back to the device's own last known reading time (persisted
            # whenever we did see a fresh entry) and only mark INACTIVE if THAT
            # is stale/missing.
            stored_reading_time = device_data.get("last_reading_time")
            stored_dt = None
            if stored_reading_time:
                try:
                    stored_dt = datetime.fromisoformat(
                        str(stored_reading_time).replace("Z", "+00:00")
                    )
                except (ValueError, AttributeError):
                    stored_dt = None

            if stored_dt is None:
                logger.info(
                    f"Device {device_data.get('name')} has no prior reading. Marking INACTIVE."
                )
                local_device_store.update_device_fields(
                    device_id,
                    {
                        "last_status": "inactive",
                        "last_error": None,
                        "last_sync_time": now_utc.isoformat(),
                    },
                )
                return

            if stored_dt.tzinfo is None:
                stored_dt = stored_dt.replace(tzinfo=timezone.utc)
            age_minutes = (now_utc - stored_dt).total_seconds() / 60
            if age_minutes > STALENESS_THRESHOLD_MINUTES:
                logger.info(
                    f"Device {device_data.get('name')} last reading is stale "
                    f"({age_minutes:.1f} min old > {STALENESS_THRESHOLD_MINUTES} min). Marking INACTIVE."
                )
                local_device_store.update_device_fields(
                    device_id,
                    {
                        "last_status": "inactive",
                        "last_error": None,
                        "last_sync_time": now_utc.isoformat(),
                    },
                )
                return

            # Still within the freshness window — just an idle poll tick, not
            # stale. Nothing was actually sent this tick, so don't touch
            # last_status: it previously got hard-set to 'success' here even
            # when the last real CTOP send had failed, which made the
            # dashboard flash "success" for a few seconds every time
            # ThingSpeak hadn't produced a fresh reading yet, then flip back
            # to 'error' the moment a new reading came in and failed again.
            logger.debug(
                f"Device {device_data.get('name')} idle this tick (last reading {age_minutes:.1f} min ago)."
            )
            local_device_store.update_device_fields(
                device_id, {"last_sync_time": now_utc.isoformat()}
            )
            return
        # ── END STALENESS GUARD ────────────────────────────────────────────────

        # Step 2: Preprocess (only reached for fresh data within 30 min)
        success, processed_data, error = preprocess_service.preprocess_data(
            device_id, raw_data, device_data=device_data
        )

        if not success:
            logger.error(
                f"Failed to preprocess data for device {device_data.get('name')}: {error}"
            )
            local_device_store.update_device_fields(
                device_id,
                {
                    "last_status": "error",
                    "last_error": error,
                    "last_sync_time": datetime.utcnow().isoformat(),
                },
            )
            local_device_store.increment_device_stats(
                device_id, fetch_success=True, send_success=False
            )
            return

        if not processed_data:
            if data_source == "emqx":
                logger.warning(
                    "MQTT reading for %s contained no processable fields", device_id
                )
                emqx_service.confirm_consumed(device_id)
            # Fresh data was fetched but preprocessing produced no entries.
            # No send was attempted, so don't overwrite last_status — see
            # the idle-tick branch above for why.
            logger.debug(
                f"No new entries to process for device {device_data.get('name')}"
            )
            local_device_store.update_device_fields(
                device_id,
                {
                    "last_reading_time": (
                        latest_reading_time.isoformat() if latest_reading_time else None
                    ),
                    "last_sync_time": datetime.utcnow().isoformat(),
                },
            )
            return

        # Step 3: Transform to CTOP format
        transformed_data = preprocess_service.transform_to_ctop_format(
            device_id, processed_data, device_data=device_data
        )

        # Step 4: Ensure we only send NEW entries to CTOP to prevent duplicates
        try:
            last_entry_id = int(device_data.get("last_processed_entry_id") or 0)
        except (ValueError, TypeError):
            last_entry_id = 0

        # Sanity guard: a channel's own last_entry_id (ThingSpeak's ground
        # truth for the highest entry_id it has ever posted) can never be
        # lower than what we've supposedly already processed. Seeing that
        # is proof last_processed_entry_id was corrupted (e.g. overwritten
        # with a different device's value in a prior race) rather than a
        # real "already handled" state — left alone, it would permanently
        # block this device from ever recognizing new data again. Self-heal
        # by treating it as unset; Step 5 below persists the real entry_id
        # once a reading is actually processed, correcting it for good.
        if data_source != "emqx" and isinstance(raw_data, dict):
            try:
                channel_last_entry_id = int(
                    raw_data.get("channel", {}).get("last_entry_id") or 0
                )
            except (ValueError, TypeError):
                channel_last_entry_id = 0

            if channel_last_entry_id and last_entry_id > channel_last_entry_id:
                logger.warning(
                    f"Device {device_id} has an impossible last_processed_entry_id "
                    f"({last_entry_id}) above its channel's own highest entry_id "
                    f"({channel_last_entry_id}) — treating as corrupted and resetting."
                )
                last_entry_id = 0

        new_processed_data = []
        new_transformed_data = []

        for i, entry in enumerate(processed_data):
            try:
                entry_id = int(entry.get("entry_id") or 0)
            except (ValueError, TypeError):
                # Non-numeric entry_id (e.g. from EMQX): treat as new data
                entry_id = 0

            if last_entry_id > 0 and entry_id <= last_entry_id:
                logger.debug(
                    f"Skipping old entry {entry_id} for device {device_id} (last processed: {last_entry_id})"
                )
                continue

            logger.info(
                f"NEW DATA detected for device {device_id}: entry_id {entry_id} > last {last_entry_id}"
            )
            new_processed_data.append(entry)
            if i < len(transformed_data):
                new_transformed_data.append(transformed_data[i])

        # Record sensor-value history for the dashboard's trend sparkline.
        # Independent of CTOP delivery outcome below — this reflects what
        # the sensor reported, not whether it was successfully relayed.
        for entry, payload in zip(new_processed_data, new_transformed_data):
            reading_history_store.record(
                device_id, entry.get("entry_id"), entry.get("LCT"), payload
            )

        if not new_transformed_data:
            if data_source == "emqx":
                emqx_service.confirm_consumed(device_id)
            # Silently skip if there's no new data (to prevent terminal spam every 15s).
            #
            # This is the main cause of the dashboard flashing "success" for
            # a few seconds and then flipping back to "error": when the
            # last CTOP send for the current entry_id failed, entry_id is
            # deliberately NOT advanced (so the failed reading gets retried
            # next tick) — but that means once ThingSpeak stops returning a
            # newer reading than last_processed_entry_id, this same entry
            # looks "already handled" and used to get unconditionally
            # stamped 'success' here, overwriting the real 'error' status
            # from the failed send. No send was attempted this tick, so
            # last_status must be left exactly as the last real attempt
            # left it.
            logger.debug(
                f"No new data for device {device_id} (last entry: {last_entry_id})"
            )
            local_device_store.update_device_fields(
                device_id,
                {
                    "last_reading_time": (
                        latest_reading_time.isoformat() if latest_reading_time else None
                    ),
                    "last_sync_time": datetime.utcnow().isoformat(),
                },
            )
            return

        # Step 5: Send to CTOP endpoints — unless this device is in a backoff
        # cooldown after repeated failures. New data isn't lost by skipping:
        # entry_id isn't advanced below, and for EMQX the drained buffer is
        # rolled back, so the same reading is retried on the next eligible tick.
        consecutive_failures = int(device_data.get("consecutive_failures") or 0)
        backoff_seconds = _ctop_backoff_seconds(consecutive_failures)
        now = datetime.now(timezone.utc)

        if backoff_seconds:
            last_attempt = None
            last_attempt_str = device_data.get("last_ctop_attempt_time")
            if last_attempt_str:
                try:
                    last_attempt = datetime.fromisoformat(
                        str(last_attempt_str).replace("Z", "+00:00")
                    )
                except (ValueError, TypeError):
                    last_attempt = None

            if last_attempt and (now - last_attempt).total_seconds() < backoff_seconds:
                logger.debug(
                    f"Device {device_data.get('name')}: CTOP backoff active "
                    f"({consecutive_failures} consecutive failures) — skipping send this tick."
                )
                if data_source == "emqx":
                    emqx_service.rollback_fetch(device_id)
                local_device_store.update_device_fields(
                    device_id, {"last_sync_time": now.isoformat()}
                )
                return

        success_count = 0
        last_send_error = None
        latest_entry_id = str(last_entry_id)

        for i, payload in enumerate(new_transformed_data):
            results = ctop_service.send_to_ctop(device_id, device_data, payload=payload)

            # Check if it was successful (results is a dict with success field)
            if isinstance(results, dict) and results.get("success"):
                success_count += 1
                latest_entry_id = str(
                    new_processed_data[i].get("entry_id", latest_entry_id)
                )
            else:
                last_send_error = (results or {}).get("error") or "CTOP delivery failed"
                break

        logger.info(
            f"Sent {success_count}/{len(new_transformed_data)} NEW payloads to CTOP for device {device_data.get('name')}"
        )

        # Track the consecutive-failure streak that the backoff check above
        # and the needs_attention UI flag both depend on.
        new_consecutive_failures = consecutive_failures + 1 if last_send_error else 0
        needs_attention = new_consecutive_failures >= CTOP_ATTENTION_THRESHOLD
        local_device_store.update_device_fields(
            device_id,
            {
                "consecutive_failures": new_consecutive_failures,
                "needs_attention": needs_attention,
                "last_ctop_attempt_time": now.isoformat(),
            },
        )
        if needs_attention and new_consecutive_failures == CTOP_ATTENTION_THRESHOLD:
            # Log once, right when the threshold is first crossed — not on
            # every subsequent failed tick while it stays flagged.
            logger.warning(
                f"Device {device_data.get('name')} ({device_id}): {new_consecutive_failures} "
                f"consecutive CTOP send failures — flagged needs_attention."
            )

        # Update local mirror (entry_id, status, sync_time, reading_time).
        # update_entry_id() has no last_error parameter, so the actual CTOP
        # error message (e.g. "HTTP 503: ...") was previously lost — the
        # device would show status 'error' with no explanation anywhere in
        # the UI. Set it explicitly, and clear it on success.
        final_status = "error" if last_send_error else "success"
        local_device_store.update_entry_id(
            device_id,
            latest_entry_id,
            last_status=final_status,
            last_reading_time=(
                latest_reading_time.isoformat() if latest_reading_time else None
            ),
        )
        if final_status == "error" and last_send_error:
            local_device_store.update_device_fields(
                device_id, {"last_error": last_send_error}
            )

        # Increment stats locally
        local_device_store.increment_device_stats(
            device_id, fetch_success=True, send_success=success_count > 0
        )

        # Confirm EMQX buffer consumption on success OR a permanent (4xx)
        # failure — see _is_permanent_ctop_failure for why a permanent
        # failure must NOT roll back. Only a transient failure rolls back
        # for a later retry.
        if data_source == "emqx":
            if success_count > 0 or _is_permanent_ctop_failure(last_send_error):
                emqx_service.confirm_consumed(device_id)
            else:
                emqx_service.rollback_fetch(device_id)

    except Exception as e:
        logger.error(f"Error processing device {device_data.get('name')}: {str(e)}")
        # Rollback EMQX buffer on unhandled exception to prevent data loss
        if device_data.get("data_source") == "emqx":
            emqx_service.rollback_fetch(device_id)
        local_device_store.update_device_fields(
            device_id,
            {
                "last_status": "error",
                "last_error": str(e),
                "last_sync_time": datetime.utcnow().isoformat(),
            },
        )
        local_device_store.increment_device_stats(
            device_id, fetch_success=False, send_success=False
        )


def _get_device_lock(device_id):
    key = str(device_id)
    with _device_locks_guard:
        lock = _device_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _device_locks[key] = lock
        return lock


def process_device_safe(device_id, device_data):
    """
    Run process_device() for a device, skipping the call entirely if that same
    device is already being processed elsewhere (e.g. the periodic scheduled
    tick and an EMQX instant on-message trigger landing at the same time).
    Whatever run is already in-flight will pick up any newly buffered data,
    so a skipped call here is never lost work.
    """
    # The Firestore lease is the fleet-wide fence. An MQTT callback or a
    # queued executor task can outlive scheduler.pause(), so re-check ownership
    # immediately before starting any new per-device work.
    if _worker_lease is not None and not _worker_lease.active:
        logger.debug(
            "Skipping device work because this host does not own the fleet lease"
        )
        return

    lock = _get_device_lock(device_id)
    if not lock.acquire(blocking=False):
        logger.debug(
            f"Device {device_id} is already being processed — skipping concurrent trigger."
        )
        return
    try:
        latest = local_device_store.get_device_by_id(device_id)
        device = latest if isinstance(latest, dict) else device_data
        if device.get("is_active", True):
            ctop_service.retry_pending(device_id, device)
        if device.get("data_source") == "emqx":
            emqx_service.drain_available(
                device_id,
                lambda: process_device(
                    device_id, local_device_store.get_device_by_id(device_id) or device
                ),
            )
        else:
            process_device(device_id, device)
    finally:
        lock.release()


def scheduled_job():
    """The main job function that runs on schedule (Firestore version)"""
    if _worker_lease is not None and not _worker_lease.active:
        logger.debug(
            "Skipping scheduled cycle because this host does not own the fleet lease"
        )
        return
    try:
        # Use DeviceCache to get active devices (minimizes Firestore reads)
        from utils.device_cache import device_cache

        devices = device_cache.get_devices()

        if not devices:
            # If cache is empty, might need a refresh or no devices exist
            logger.info("No active devices found in cache.")
            return

        logger.info(f"Starting parallel processing for {len(devices)} devices...")

        # Phase 1 Optimization: Parallel Processing via ThreadPoolExecutor
        max_workers = getattr(Config, "SCHEDULER_MAX_WORKERS", 20)

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            # Create a dictionary of futures to device names for better error reporting
            future_to_device = {
                executor.submit(process_device_safe, device["id"], device): device.get(
                    "name", "Unknown"
                )
                for device in devices
            }

            for future in concurrent.futures.as_completed(future_to_device):
                device_name = future_to_device[future]
                try:
                    future.result()
                except Exception as e:
                    logger.error(
                        f"Parallel processing failed for device {device_name}: {str(e)}"
                    )

        logger.info("Parallel processing cycle complete.")

    except Exception as e:
        logger.error(f"Error in scheduled job: {str(e)}")


def sync_mirror_job():
    """Publish delivery counters and cursors once per hour."""
    if telemetry_worker_active():
        local_device_store.sync_to_firebase()


def refresh_configuration_job():
    """Refresh targets and MQTT settings independently of delivery counters."""
    if not telemetry_worker_active():
        return
    from utils.delivery_config import refresh_delivery_config
    from utils.device_cache import device_cache

    def active_mqtt_devices():
        return {
            d["id"]: d
            for d in device_cache.get_devices()
            if d.get("data_source") == "emqx"
        }

    previous = active_mqtt_devices()
    try:
        refresh_delivery_config()
    except Exception as exc:
        logger.warning("Could not refresh delivery configuration: %s", exc)
        return
    if not telemetry_worker_active():
        return

    current = active_mqtt_devices()
    for device_id, old in previous.items():
        new = current.get(device_id)
        if new is None:
            emqx_service.unsubscribe_device(device_id)
        elif any(
            old.get(key) != new.get(key)
            for key in old.keys() | new.keys()
            if key.startswith("emqx_")
        ):
            emqx_service.subscribe_device(device_id, new)


_scheduler_lock_file = None  # kept referenced so the OS-level lock isn't released by GC
_worker_lease = None


def _acquire_scheduler_ownership():
    """
    Ensure only one process owns the scheduler/EMQX clients when this app is
    run under multiple Gunicorn workers (each worker imports app.py and calls
    init_scheduler() independently — without this guard, N workers means N
    BackgroundScheduler instances all polling and posting the same devices,
    and N MQTT clients fighting over the same client_id).

    Uses a non-blocking exclusive file lock (see utils/proc_lock.py — fcntl
    on POSIX, msvcrt on Windows): the first worker to start wins the lock
    and runs the scheduler; the rest skip it.
    """
    from utils.proc_lock import acquire_exclusive_lock

    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    instance_dir = os.path.join(base_dir, "instance")
    lock_path = os.path.join(instance_dir, "scheduler.lock")

    lock_file = acquire_exclusive_lock(lock_path)
    if lock_file is None:
        return False

    global _scheduler_lock_file
    _scheduler_lock_file = lock_file
    return True


def init_scheduler(app):
    """
    Initialize the scheduler with the Flask app

    Args:
        app: Flask application instance
    """
    if not _acquire_scheduler_ownership():
        logger.info(
            "Another worker process already owns the scheduler/EMQX clients "
            "— skipping scheduler startup in this worker."
        )
        return

    emqx_service.use_installation_client_ids()
    interval_seconds = Config.SCHEDULER_INTERVAL_SECONDS

    # Add the scheduled job
    scheduler.add_job(
        func=scheduled_job,
        trigger=IntervalTrigger(seconds=interval_seconds),
        id="iot_data_pipeline_firestore",
        name="IoT Data Pipeline Job (Local Cache)",
        replace_existing=True,
    )

    # Add the hourly sync job
    scheduler.add_job(
        func=sync_mirror_job,
        trigger=IntervalTrigger(hours=1),
        id="mirror_sync_job",
        name="Hourly Delivery Progress Sync",
        replace_existing=True,
    )
    scheduler.add_job(
        func=refresh_configuration_job,
        trigger=IntervalTrigger(
            seconds=max(
                60, int(os.environ.get("DELIVERY_CONFIG_REFRESH_SECONDS", "120"))
            )
        ),
        id="delivery_config_refresh",
        name="Delivery Configuration Refresh",
        replace_existing=True,
    )

    # Start paused: the Firestore lease elects one telemetry worker across
    # separate servers. Other hosts keep serving HTTP but do not subscribe to
    # MQTT or run the scheduled delivery jobs.
    try:
        scheduler.start(paused=True)

        def activate_worker():
            from utils.delivery_config import refresh_delivery_config
            from utils.device_cache import device_cache

            refresh_delivery_config()
            if not _worker_lease.owns_current_lease:
                raise RuntimeError(
                    "The lease expired while refreshing device configuration"
                )
            emqx_service.subscribe_all_devices(device_cache.get_devices())
            if not _worker_lease.owns_current_lease:
                raise RuntimeError(
                    "The lease expired while starting MQTT subscriptions"
                )
            scheduler.resume()
            logger.info("This host acquired the shared telemetry worker lease")

        def deactivate_worker():
            if scheduler.running:
                scheduler.pause()
            emqx_service.shutdown()
            logger.warning(
                "This host is in telemetry standby; another host owns the shared lease"
            )

        global _worker_lease
        _worker_lease = FirestoreWorkerLease(
            firestore_service.db,
            activate_worker,
            deactivate_worker,
            lease_seconds=int(os.environ.get("SCHEDULER_LEASE_SECONDS", "60")),
            poll_seconds=int(os.environ.get("SCHEDULER_LEASE_POLL_SECONDS", "15")),
        )
        _worker_lease.start()
        atexit.register(_worker_lease.stop)
        logger.info(
            "Firestore Scheduler initialized in standby-aware mode with %s second interval",
            interval_seconds,
        )

    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as e:
        if scheduler.running:
            scheduler.pause()
        if "Scheduler is already running" in str(e):
            logger.info("Scheduler is already running, skipping start.")
        else:
            logger.error(f"Failed to start scheduler: {str(e)}")


def telemetry_worker_active():
    """Return whether this host currently owns the shared telemetry lease."""
    return bool(_worker_lease and _worker_lease.active)


def telemetry_worker_role():
    """Distinguish a verified standby from a worker with no confirmed leader."""
    if telemetry_worker_active():
        return "running"
    if _worker_lease and _worker_lease.peer_active:
        return "standby"
    return "waiting-for-worker"


def reschedule_job(seconds):
    """
    Reschedule the IoT Data Pipeline job with a new interval (Firestore)

    Args:
        seconds: New interval in seconds
    """
    if seconds < 1:
        logger.error(f"Invalid interval: {seconds}. Must be >= 1.")
        return False

    try:
        scheduler.reschedule_job(
            "iot_data_pipeline_firestore", trigger=IntervalTrigger(seconds=seconds)
        )
        logger.info(
            f"Rescheduled Firestore IoT Data Pipeline to {seconds} second interval"
        )
        return True
    except Exception as e:
        logger.error(f"Failed to reschedule job: {str(e)}")
        return False
