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
        self._poll_seconds = max(5, int(poll_seconds))
        self._owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex}"
        self._reference = db.collection("runtime_locks").document("telemetry_worker")
        self._stop = threading.Event()
        self._active = False
        self._thread = threading.Thread(
            target=self._run,
            name="firestore-worker-lease",
            daemon=True,
        )

    @property
    def active(self):
        return self._active

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=2)
        self._set_active(False)
        self._release()

    def _set_active(self, active):
        if self._active == active:
            return
        self._active = active
        try:
            (self._on_active if active else self._on_standby)()
        except Exception:
            logger.exception("Could not apply telemetry worker role change")

    def _claim_or_renew(self):
        now = datetime.now(timezone.utc)
        lease_until = now + timedelta(seconds=self._lease_seconds)

        @firestore.transactional
        def transaction_body(transaction):
            snapshot = self._reference.get(transaction=transaction)
            data = snapshot.to_dict() or {}
            current_owner = data.get("owner")
            expires_at = data.get("expires_at")
            if current_owner and current_owner != self._owner and expires_at:
                if expires_at > now:
                    return False
            transaction.set(
                self._reference,
                {
                    "owner": self._owner,
                    "host": socket.gethostname(),
                    "expires_at": lease_until,
                    "updated_at": firestore.SERVER_TIMESTAMP,
                },
            )
            return True

        return transaction_body(self._db.transaction())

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
                    self._set_active(True)
                else:
                    self._set_active(False)
            except Exception:
                logger.exception("Telemetry worker lease check failed")
                # Fail closed: stop consuming and processing if ownership
                # cannot be renewed before another host claims the lease.
                self._set_active(False)
            self._stop.wait(self._poll_seconds)
