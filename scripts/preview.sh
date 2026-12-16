#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PORT="${PORT:-8090}"
LOCAL_URL="http://127.0.0.1:${PORT}"
VENV="${PREVIEW_VENV:-$ROOT/.venv}"
TUNNEL_PID=""
APP_PID=""
usage() { echo "Usage: bash scripts/preview.sh [--tunnel]"; }
case "${1:-}" in ""|--tunnel) ;; -h|--help) usage; exit 0 ;; *) usage >&2; exit 2 ;; esac
WITH_TUNNEL=0
[ "${1:-}" != "--tunnel" ] || WITH_TUNNEL=1
cleanup() {
    [ -z "$TUNNEL_PID" ] || kill "$TUNNEL_PID" 2>/dev/null || true
    [ -z "$APP_PID" ] || kill "$APP_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM
command -v python3 >/dev/null 2>&1 || { echo "Python 3.11 or later is required." >&2; exit 1; }
PYTHON_VERSION="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' || {
    echo "Python 3.11 or later is required. Found $PYTHON_VERSION." >&2; exit 1;
}
if [ ! -x "$VENV/bin/python" ]; then
    python3 -m venv "$VENV" || {
        echo "Could not create the virtual environment. Install python3-venv and rerun." >&2
        exit 1
    }
fi
"$VENV/bin/python" -m pip install --disable-pip-version-check -r requirements.txt
"$VENV/bin/python" -c 'import socket, sys; s=socket.socket(); s.bind(("127.0.0.1", int(sys.argv[1])))' "$PORT" 2>/dev/null || {
    echo "Port $PORT is already in use. Stop the existing service or choose another PORT." >&2
    exit 1
}
export PREVIEW_TELEMETRY_MONITOR=true PORT
"$VENV/bin/python" scripts/local_preview.py >"$VENV/preview.out.log" 2>"$VENV/preview.err.log" &
APP_PID=$!
deadline=$(( $(date +%s) + 180 ))
until curl --fail --silent "$LOCAL_URL/health" >/dev/null; do
    if ! kill -0 "$APP_PID" 2>/dev/null || [ "$(date +%s)" -ge "$deadline" ]; then
        echo "Dashboard health check failed. See $VENV/preview.err.log" >&2; exit 1
    fi
    sleep 2
done
kill -0 "$APP_PID" 2>/dev/null || { echo "Preview process exited before health verification." >&2; exit 1; }
echo "Dashboard is ready: $LOCAL_URL"
if [ "$WITH_TUNNEL" -eq 0 ]; then
    echo "Press Ctrl+C to stop the preview."; wait "$APP_PID"; exit $?
fi
mkdir -p .tools
case "$(uname -m)" in
    x86_64|amd64) ASSET=cloudflared-linux-amd64 ;;
    aarch64|arm64) ASSET=cloudflared-linux-arm64 ;;
    *) echo "Unsupported Cloudflare Tunnel architecture: $(uname -m)" >&2; exit 1 ;;
esac
CLOUDFLARED="$ROOT/.tools/cloudflared"
if [ ! -x "$CLOUDFLARED" ] || [ "$(find "$CLOUDFLARED" -mtime +30 -print -quit 2>/dev/null)" ]; then
    echo "Downloading or refreshing Cloudflare Tunnel client..."
    TEMP_DOWNLOAD="$CLOUDFLARED.download"
    curl --fail --location --silent --show-error "https://github.com/cloudflare/cloudflared/releases/latest/download/$ASSET" -o "$TEMP_DOWNLOAD"
    chmod 755 "$TEMP_DOWNLOAD"
    "$TEMP_DOWNLOAD" --version >/dev/null || { rm -f "$TEMP_DOWNLOAD"; echo "Downloaded Cloudflare Tunnel client failed its version check." >&2; exit 1; }
    mv "$TEMP_DOWNLOAD" "$CLOUDFLARED"
fi
"$CLOUDFLARED" tunnel --no-autoupdate --url "$LOCAL_URL" >"$VENV/tunnel.log" 2>&1 &
TUNNEL_PID=$!
echo "Waiting for the temporary dashboard link..."
deadline=$(( $(date +%s) + 90 ))
while [ "$(date +%s)" -lt "$deadline" ]; do
    LINK="$(sed -nE 's#.*(https://[[:alnum:]-]+\.trycloudflare\.com).*#\1#p' "$VENV/tunnel.log" | head -1 || true)"
    if [ -n "$LINK" ]; then
        echo "Public dashboard link: $LINK"
        echo "Temporary link, available only while this process runs. Press Ctrl+C to stop."
        wait "$APP_PID"; exit $?
    fi
    if ! kill -0 "$TUNNEL_PID" 2>/dev/null; then echo "Tunnel failed. See $VENV/tunnel.log" >&2; exit 1; fi
    sleep 2
done
echo "Timed out waiting for a tunnel URL. See $VENV/tunnel.log" >&2
exit 1
