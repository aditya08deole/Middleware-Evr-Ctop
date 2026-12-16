import os
from flask import Blueprint, jsonify, request
from models import Log, ProcessedData
from services import ThingSpeakService, PreprocessService, CTOPService
import concurrent.futures
from config import Config

data_bp = Blueprint("data", __name__, url_prefix="/data")

# Initialize services
thingspeak_service = ThingSpeakService()
preprocess_service = PreprocessService()
ctop_service = CTOPService()


@data_bp.route("/fetch-all", methods=["POST"])
def fetch_all_devices():
    """Trigger the full pipeline (fetch → preprocess → CTOP) for all active devices"""
    import os

    use_firebase = os.environ.get("USE_FIREBASE", "false").lower() == "true"

    try:
        if use_firebase:
            from firebase.firestore_service import FirestoreService
            from routes.device_routes_firestore import _sync_device_data

            fs = FirestoreService()
            devices = fs.list_devices(filters={"is_active": True}, limit=1000)

            def _sync_one(device):
                device_id = device.get("id")
                try:
                    success, error, ctop_results = _sync_device_data(device_id, device)
                    return device_id, {
                        "success": success,
                        "error": error,
                        "device_name": device.get("name"),
                        "ctop_results": ctop_results,
                    }
                except Exception as e:
                    return device_id, {
                        "success": False,
                        "error": str(e),
                        "device_name": device.get("name"),
                    }

            # Same parallel-fan-out pattern as the periodic scheduler
            # (utils/scheduler_firestore.py) — this endpoint used to fetch
            # devices one at a time, taking roughly N x per-device latency
            # for N devices instead of running them concurrently.
            results = {}
            max_workers = getattr(Config, "SCHEDULER_MAX_WORKERS", 20)
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=max_workers
            ) as executor:
                for device_id, result in executor.map(_sync_one, devices):
                    results[device_id] = result
        else:
            from models import Device

            devices = Device.query.filter_by(is_active=True).all()
            results = {}
            for device in devices:
                try:
                    from routes.device_routes import _sync_device_data

                    success, error, _ = _sync_device_data(device)
                    results[str(device.id)] = {
                        "success": success,
                        "error": error,
                        "device_name": device.name,
                    }
                except Exception as dev_err:
                    results[str(device.id)] = {
                        "success": False,
                        "error": str(dev_err),
                        "device_name": device.name,
                    }

        summary = {
            "total_devices": len(results),
            "successful": sum(1 for r in results.values() if r.get("success")),
            "failed": sum(1 for r in results.values() if not r.get("success")),
            "details": results,
        }

        return jsonify({"success": True, "data": summary})

    except Exception as e:
        return (
            jsonify({"success": False, "error": f"Failed to fetch data: {str(e)}"}),
            500,
        )


@data_bp.route("/logs", methods=["GET"])
def get_all_logs():
    """Get all logs with optional filtering"""
    limit = max(1, min(request.args.get("limit", 100, type=int), 1000))
    log_type = request.args.get("type")
    device_id = request.args.get("device_id")
    if os.environ.get("USE_FIREBASE", "false").lower() == "true":
        from firebase.firestore_service import FirestoreService

        logs = FirestoreService().get_logs(
            device_id=device_id, log_type=log_type, limit=limit
        )
        return jsonify({"success": True, "data": logs})

    query = Log.query

    if log_type:
        query = query.filter_by(log_type=log_type)

    if device_id:
        query = query.filter_by(device_id=device_id)

    logs = query.order_by(Log.created_at.desc()).limit(limit).all()

    return jsonify({"success": True, "data": [log.to_dict() for log in logs]})


@data_bp.route("/processed", methods=["GET"])
def get_processed_data():
    """Get processed data with optional filtering"""
    limit = max(1, min(request.args.get("limit", 100, type=int), 1000))
    device_id = request.args.get("device_id")
    if os.environ.get("USE_FIREBASE", "false").lower() == "true":
        from firebase.firestore_service import FirestoreService

        rows = FirestoreService().get_processed_data(device_id=device_id, limit=limit)
        return jsonify({"success": True, "data": rows})

    query = ProcessedData.query

    if device_id:
        query = query.filter_by(device_id=device_id)

    data = query.order_by(ProcessedData.created_at.desc()).limit(limit).all()

    return jsonify({"success": True, "data": [item.to_dict() for item in data]})


@data_bp.route("/stats", methods=["GET"])
def get_stats():
    """Get system statistics (supports both SQLite and Firestore)"""
    import os

    use_firebase = os.environ.get("USE_FIREBASE", "false").lower() == "true"

    if use_firebase:
        # Use Firestore
        from firebase.firestore_service import FirestoreService

        fs = FirestoreService()

        if not fs.is_initialized():
            return jsonify({"success": False, "error": "Firestore unavailable"}), 503
        return jsonify({"success": True, "data": fs.get_stats()})

    # Fallback to SQLite
    from models import Device

    total_devices = Device.query.count()
    active_devices = Device.query.filter_by(is_active=True).count()

    total_logs = Log.query.count()
    error_logs = Log.query.filter_by(status="error").count()

    total_processed = ProcessedData.query.count()

    return jsonify(
        {
            "success": True,
            "data": {
                "total_devices": total_devices,
                "active_devices": active_devices,
                "total_logs": total_logs,
                "error_logs": error_logs,
                "total_processed": total_processed,
            },
        }
    )
