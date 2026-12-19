from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from utils.firestore_worker_lease import FirestoreWorkerLease


def test_worker_state_changes_only_after_callback_succeeds():
    calls = []

    def activate():
        calls.append("active")
        if calls.count("active") == 1:
            raise RuntimeError("temporary activation error")

    lease = FirestoreWorkerLease(
        db=MagicMock(),
        on_active=activate,
        on_standby=lambda: calls.append("standby"),
    )

    assert lease._set_active(True) is False
    assert lease.active is False
    assert lease._set_active(True) is True
    assert lease.active is True
    assert calls == ["active", "active"]


def test_lease_heartbeat_interval_is_bounded_by_lease_expiry():
    lease = FirestoreWorkerLease(
        db=MagicMock(),
        on_active=lambda: None,
        on_standby=lambda: None,
        lease_seconds=30,
        poll_seconds=60,
    )

    assert lease._lease_seconds == 30
    assert lease._poll_seconds == 10


def test_processing_fence_closes_even_if_standby_callback_fails():
    calls = []

    def standby():
        calls.append("standby")
        if calls.count("standby") == 1:
            raise RuntimeError("temporary shutdown error")

    lease = FirestoreWorkerLease(
        db=MagicMock(),
        on_active=lambda: calls.append("active"),
        on_standby=standby,
    )
    assert lease._set_active(True) is True
    assert lease.active is True

    assert lease._set_active(False) is False
    assert lease.active is False
    assert lease._set_active(True) is True
    assert lease.active is True
    assert lease._set_active(False) is True
    assert calls == ["active", "standby", "active", "standby"]


def test_expired_lease_fences_processing_and_standby_readiness():
    lease = FirestoreWorkerLease(MagicMock(), lambda: None, lambda: None)
    now = datetime.now(timezone.utc)
    assert lease._set_active(True)

    lease._owned_until = now - timedelta(seconds=1)
    assert not lease.active
    assert not lease.owns_current_lease

    lease._peer_until = now + timedelta(seconds=30)
    assert lease.peer_active
    lease._peer_until = now - timedelta(seconds=1)
    assert not lease.peer_active
