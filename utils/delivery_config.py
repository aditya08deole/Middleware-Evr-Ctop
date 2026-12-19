"""Load the shared delivery configuration from Firestore."""

from firebase.firestore_service import FirestoreService
from services.ctop_service import set_ctop_hosts
from services.preprocess_service import set_ctop_field_map_overrides
from utils.local_device_store import local_device_store


def refresh_delivery_config():
    """Load current device settings, destinations, and output field names."""
    firestore = FirestoreService()
    hosts = firestore.get_named_settings("ctop_hosts", timeout=5)
    mapping = firestore.get_named_settings("ctop_field_mapping", timeout=5)
    if not local_device_store.sync_from_firebase(fresh=True, timeout=8):
        raise RuntimeError("Could not load device configuration from Firestore")
    set_ctop_hosts(hosts.get("hosts") or [])
    set_ctop_field_map_overrides(mapping.get("overrides") or {})
