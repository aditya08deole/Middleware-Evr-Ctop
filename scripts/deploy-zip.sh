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

if [ "$(realpath "$ROOT")" = "$(realpath -m "$DEPLOY_DIR")" ]; then
    echo "Extract the deployment ZIP to a staging directory, then run this script from there." >&2
    exit 1
fi

for path in .env encryption.key service-account-key.json docker-compose.yml scripts/preflight.sh; do
    if [ ! -s "$path" ]; then
        echo "Required file is missing or empty in the deployment ZIP: $path" >&2
        exit 1
    fi
done

if ! grep -q '^USE_FIREBASE=true$' .env; then
    echo ".env in the ZIP must set USE_FIREBASE=true." >&2
    exit 1
fi

if [ ! -d "$DEPLOY_DIR" ]; then
    sudo mkdir -p "$DEPLOY_DIR"
    sudo chown "$DEPLOY_USER:$DEPLOY_USER" "$DEPLOY_DIR"
fi

# Overlay application files while preserving instance data, backups, and deploy state.
cp -a "$ROOT/." "$DEPLOY_DIR/"
chmod 600 "$DEPLOY_DIR/.env" "$DEPLOY_DIR/encryption.key" "$DEPLOY_DIR/service-account-key.json"
mkdir -p "$DEPLOY_DIR/instance" "$DEPLOY_DIR/backups"

sudo bash "$DEPLOY_DIR/scripts/bootstrap-ubuntu.sh" --deploy-dir "$DEPLOY_DIR" --skip-start
bash "$DEPLOY_DIR/scripts/preflight.sh"
sudo -u "$DEPLOY_USER" env DEPLOY_DIR="$DEPLOY_DIR" bash "$DEPLOY_DIR/scripts/deploy.sh" --skip-tests
sudo systemctl start ctop-middleware.service

curl --fail --show-error --retry 20 --retry-delay 3 --retry-connrefused \
    http://127.0.0.1:8090/health
echo
echo "Deployment from ZIP completed. Dashboard: http://<SERVER_ADDRESS>/"
