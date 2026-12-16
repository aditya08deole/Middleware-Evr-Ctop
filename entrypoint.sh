#!/usr/bin/env bash
set -euo pipefail

echo "Starting Evara IoT Middleware..."

# instance/ is a bind mount, so it may arrive owned by the host user. The
# container no longer runs as root and cannot chmod 777 it (nor should it —
# that made the directory world-writable on the host). Instead, verify it is
# actually writable and say so clearly if it is not, rather than failing
# later with an opaque SQLite or lock-file error.
if [ ! -w /app/instance ]; then
    echo "FATAL: /app/instance is not writable by $(id -un) (uid $(id -u))." >&2
    echo "       instance/ is bind-mounted from the host and keeps the host's" >&2
    echo "       numeric owner. Fix on the host with:" >&2
    echo "         sudo chown -R $(id -u):$(id -g) instance" >&2
    echo "       or rebuild with matching ids:" >&2
    echo "         docker compose build --build-arg APP_UID=\$(id -u) --build-arg APP_GID=\$(id -g)" >&2
    exit 1
fi

# The SQLite schema only matters in the SQLite fallback mode. In the real
# deployment (USE_FIREBASE=true) devices live in Firestore and the local
# SQLite file is just a read cache written by utils/local_device_store, so
# running db.create_all() at every boot did nothing useful — it only created
# a set of empty tables that no longer reflect how the app stores anything,
# which is actively misleading when debugging.
USE_FIREBASE_LOWER=$(printf '%s' "${USE_FIREBASE:-false}" | tr '[:upper:]' '[:lower:]')
if [ "$USE_FIREBASE_LOWER" = "true" ]; then
    echo "Firestore mode — skipping SQLite schema init (devices live in Firestore)."
else
    echo "SQLite mode — initializing database schema..."
    python - <<'PY'
from app import create_app
from models import db

app = create_app("production")
with app.app_context():
    db.create_all()
    print("Database initialized successfully.")
PY
fi

# Device state, scheduler and MQTT buffers live in process memory. Separate
# workers cannot safely share them, even though a lock prevents duplicate
# schedulers. A single worker with threads keeps all requests in the owner
# process while still allowing concurrent I/O-bound requests.
if [ "${GUNICORN_WORKERS:-1}" != "1" ]; then
    echo "WARNING: GUNICORN_WORKERS=${GUNICORN_WORKERS} is unsafe with the in-memory device store; using one worker." >&2
fi
GUNICORN_WORKERS=1

exec gunicorn \
    --bind "0.0.0.0:${PORT:-8090}" \
    --workers "${GUNICORN_WORKERS}" \
    --threads "${GUNICORN_THREADS:-8}" \
    --timeout "${GUNICORN_TIMEOUT:-120}" \
    --graceful-timeout "${GUNICORN_GRACEFUL_TIMEOUT:-25}" \
    --keep-alive 5 \
    --worker-tmp-dir /dev/shm \
    --access-logfile - \
    --error-logfile - \
    app:app
