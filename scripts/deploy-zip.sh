#!/usr/bin/env bash
set -euo pipefail

if [ "$(id -u)" -eq 0 ]; then
    echo "Run this script as your normal deployment user, without sudo." >&2
    exit 1
fi

DEPLOY_DIR="${DEPLOY_DIR:-/opt/ctop-middleware}"
DEPLOY_USER="$(id -un)"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

ROOT_REAL="$(realpath "$ROOT")"
DEPLOY_REAL="$(realpath -m "$DEPLOY_DIR")"
IN_PLACE=0
if [ "$ROOT_REAL" = "$DEPLOY_REAL" ]; then
    IN_PLACE=1
elif [[ "$ROOT_REAL" == "$DEPLOY_REAL"/* || "$DEPLOY_REAL" == "$ROOT_REAL"/* ]]; then
    echo "The ZIP folder and deployment folder must not contain one another." >&2
    exit 1
fi

for path in .env encryption.key service-account-key.json docker-compose.yml scripts/preflight.sh; do
    if [ ! -s "$path" ]; then
        echo "Required file is missing or empty in the deployment ZIP: $path" >&2
        exit 1
    fi
done

if ! grep -Eq '^USE_FIREBASE=true\r?$' .env; then
    echo ".env in the ZIP must set USE_FIREBASE=true." >&2
    exit 1
fi

if [ ! -d "$DEPLOY_DIR" ]; then
    sudo mkdir -p "$DEPLOY_DIR"
    sudo chown "$DEPLOY_USER:$DEPLOY_USER" "$DEPLOY_DIR"
fi

# The simple first-install path extracts directly into DEPLOY_DIR. Keep the
# staging-directory path available for operators who prefer to unpack elsewhere.
if [ "$IN_PLACE" -eq 0 ]; then
    cp -a "$ROOT/." "$DEPLOY_DIR/"
fi
chmod 600 "$DEPLOY_DIR/.env" "$DEPLOY_DIR/encryption.key" "$DEPLOY_DIR/service-account-key.json"
mkdir -p "$DEPLOY_DIR/instance" "$DEPLOY_DIR/backups"

sudo bash "$DEPLOY_DIR/scripts/bootstrap-ubuntu.sh" --deploy-dir "$DEPLOY_DIR" --skip-start
sudo -u "$DEPLOY_USER" bash "$DEPLOY_DIR/scripts/preflight.sh"
sudo -u "$DEPLOY_USER" env DEPLOY_DIR="$DEPLOY_DIR" bash "$DEPLOY_DIR/scripts/deploy.sh" --skip-tests
sudo systemctl start ctop-middleware.service

curl --fail --show-error --retry 20 --retry-delay 3 --retry-connrefused \
    http://127.0.0.1:8090/health
echo
sudo systemctl enable --now ctop-cloudflare-tunnel.service
TUNNEL_DEADLINE=$(( $(date +%s) + 90 ))
until [ -s "$DEPLOY_DIR/public-url" ]; do
    if [ "$(date +%s)" -ge "$TUNNEL_DEADLINE" ]; then
        echo "Cloudflare Quick Tunnel did not provide a link; inspect: sudo journalctl -u ctop-cloudflare-tunnel" >&2
        exit 1
    fi
    sleep 2
done
echo "Deployment from ZIP completed. Dashboard: $(cat "$DEPLOY_DIR/public-url")"
