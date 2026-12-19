"""Coordinate one telemetry scheduler across multiple application hosts."""

from datetime import datetime, timedelta, timezone
import logging
import os
import socket
import threading
import uuid

from google.cloud import firestore

logger = logging.getLogger(__name__)


class FirestoreWorkerLease:
    """Maintain a short Firestore lease and notify on worker role changes.

    The local scheduler file lock still elects one Gunicorn process per host.
    This lease elects one of those host processes across the fleet. If a host
    exits, another host can acquire the lease after it expires.
    """

    def __init__(self, db, on_active, on_standby, lease_seconds=60, poll_seconds=15):
        if db is None:
            raise RuntimeError("Firestore is required for the multi-host worker lease")
        self._db = db
        self._on_active = on_active
        self._on_standby = on_standby
        self._lease_seconds = max(30, int(lease_seconds))
        self._poll_seconds = min(
            max(5, int(poll_seconds)), max(5, self._lease_seconds // 3)
        )
        self._owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex}"
        self._reference = db.collection("runtime_locks").document("telemetry_worker")
        self._stop = threading.Event()
        self._active = False
        self._applied_active = False
        self._owned_until = None
        self._peer_until = None
        self._state_lock = threading.Lock()
        self._transition_lock = threading.Lock()
        self._thread = threading.Thread(
            target=self._run,
            name="firestore-worker-lease",
            daemon=True,
        )

    @property
    def active(self):
        with self._state_lock:
            return self._active and (
                self._owned_until is None
                or self._owned_until > datetime.now(timezone.utc)
            )

    @property
    def owns_current_lease(self):
        with self._state_lock:
            return bool(
                self._owned_until and self._owned_until > datetime.now(timezone.utc)
            )

    @property
    def peer_active(self):
        with self._state_lock:
            return bool(
                self._peer_until and self._peer_until > datetime.now(timezone.utc)
            )

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=max(5, self._poll_seconds))
        self._set_active(False)
        if self._thread.is_alive():
            # Do not release a lease while a delayed heartbeat may still be
            # running. The lease expires naturally, avoiding two active owners.
            logger.warning(
                "Lease thread did not stop promptly; leaving lease to expire"
            )
        else:
            self._release()

    def _set_active(self, active):
        with self._transition_lock:
            with self._state_lock:
                if active and self._active and self._applied_active:
                    return True
                if not active:
                    # Lose the local processing fence before doing shutdown
                    # work. If shutdown raises, queued tasks still fail closed.
                    self._active = False
                if self._applied_active == active:
                    return True
            try:
                (self._on_active if active else self._on_standby)()
            except Exception:
                logger.exception("Could not apply telemetry worker role change")
                with self._state_lock:
                    # The callback may have partly changed the service state.
                    # Force the next heartbeat to reapply its desired role.
                    self._applied_active = None
                return False
            with self._state_lock:
                self._applied_active = active
                if active:
                    self._active = True
            return True

    def _claim_or_renew(self):
        @firestore.transactional
        def transaction_body(transaction):
            snapshot = self._reference.get(
                transaction=transaction, retry=None, timeout=5
            )
            now = datetime.now(timezone.utc)
            data = snapshot.to_dict() or {}
            current_owner = data.get("owner")
            expires_at = data.get("expires_at")
            if current_owner and current_owner != self._owner and expires_at:
                if expires_at > now:
                    return False, expires_at if data.get("ready", True) else None
            lease_until = now + timedelta(seconds=self._lease_seconds)
            transaction.set(
                self._reference,
                {
                    "owner": self._owner,
                    "host": socket.gethostname(),
                    "expires_at": lease_until,
                    "ready": self.active,
                    "updated_at": firestore.SERVER_TIMESTAMP,
                },
            )
            return True, lease_until

        owns_lease, expiry = transaction_body(self._db.transaction())
        with self._state_lock:
            was_current = self._owned_until and self._owned_until > datetime.now(
                timezone.utc
            )
            self._owned_until = expiry if owns_lease else None
            self._peer_until = None if owns_lease else expiry
            if not owns_lease or not was_current:
                self._active = False
        return owns_lease

    def _release(self):
        now = datetime.now(timezone.utc)

        @firestore.transactional
        def transaction_body(transaction):
            snapshot = self._reference.get(transaction=transaction)
            data = snapshot.to_dict() or {}
            if data.get("owner") == self._owner:
                transaction.set(
                    self._reference,
                    {
                        "owner": "",
                        "expires_at": now,
                        "updated_at": firestore.SERVER_TIMESTAMP,
                    },
                )

        try:
            transaction_body(self._db.transaction())
        except Exception:
            logger.exception("Could not release telemetry worker lease; it will expire")

    def _run(self):
        while not self._stop.is_set():
            try:
                owns_lease = self._claim_or_renew()
                if owns_lease:
                    if not self._set_active(True):
                        self._set_active(False)
                        self._release()
                else:
                    self._set_active(False)
            except Exception:
                logger.exception("Telemetry worker lease check failed")
                # Fail closed: stop consuming and processing if ownership
                # cannot be renewed before another host claims the lease.
                with self._state_lock:
                    self._peer_until = None
                self._set_active(False)
            self._stop.wait(self._poll_seconds)
