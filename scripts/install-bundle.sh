#!/usr/bin/env bash
# One-command installer for the self-contained release folder.
set -Eeuo pipefail

DEPLOY_DIR="${DEPLOY_DIR:-/opt/ctop-middleware}"
SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PAYLOAD="$SOURCE_DIR/payload.zip"
CHECKSUM="$SOURCE_DIR/payload.zip.sha256"
INSTALL_MARKER="$DEPLOY_DIR/.bundle-install-in-progress"

die() { printf 'Install failed: %s\n' "$*" >&2; exit 1; }

if [[ "$(id -u)" -ne 0 ]]; then
    exec sudo env DEPLOY_DIR="$DEPLOY_DIR" bash "$SOURCE_DIR/install.sh" "$@"
fi

[[ -s "$PAYLOAD" && -s "$CHECKSUM" ]] || die "payload.zip or its checksum is missing from $SOURCE_DIR"
command -v sha256sum >/dev/null || die "sha256sum is required"
command -v python3 >/dev/null || die "Python 3 is required to unpack the release"

printf 'Server: %s\n' "$(hostnamectl --static 2>/dev/null || hostname)"
printf 'Private IPs: %s\n' "$(hostname -I 2>/dev/null || true)"
PUBLIC_IP="$(curl -4 -fsS --max-time 5 https://api.ipify.org 2>/dev/null || true)"
if [[ -n "$PUBLIC_IP" ]]; then
    printf 'Detected public egress IP: %s (not needed by Cloudflare Tunnel)\n' "$PUBLIC_IP"
fi
printf 'OS: %s\n' "$(. /etc/os-release 2>/dev/null; printf '%s' "${PRETTY_NAME:-unknown}")"
printf 'Architecture: %s\n' "$(dpkg --print-architecture 2>/dev/null || uname -m)"

(cd "$SOURCE_DIR" && sha256sum --check --status payload.zip.sha256) || die "payload checksum verification failed"

if [[ -d "$DEPLOY_DIR" && ! -e "$INSTALL_MARKER" ]] && find "$DEPLOY_DIR" -mindepth 1 -maxdepth 1 \
    ! -name install.sh ! -name payload.zip ! -name payload.zip.sha256 \
    ! -name release-info.json ! -name .bundle-install-in-progress \
    -print -quit | grep -q .; then
    die "$DEPLOY_DIR already contains an installation; use the GitHub deployment workflow for upgrades"
fi

DEPLOY_USER="${SUDO_USER:-root}"
[[ "$DEPLOY_USER" != root ]] || die "Run with sudo from the normal server user account"
DEPLOY_GROUP="$(id -gn "$DEPLOY_USER")"
[[ -r /etc/os-release ]] || die "This installer supports Ubuntu 22.04 and 24.04 only"
. /etc/os-release
[[ "${ID:-}" == ubuntu && ( "${VERSION_ID:-}" == 22.04 || "${VERSION_ID:-}" == 24.04 ) ]] || \
    die "This installer supports Ubuntu 22.04 and 24.04 only; detected ${PRETTY_NAME:-unknown}"
command -v runuser >/dev/null || die "runuser is required (install util-linux)"
STAGE="$(mktemp -d /tmp/ctop-install.XXXXXX)"
cleanup() { rm -rf -- "$STAGE"; }
trap cleanup EXIT
chown "$DEPLOY_USER:$DEPLOY_GROUP" "$STAGE"
chmod 700 "$STAGE"
runuser -u "$DEPLOY_USER" -- python3 -m zipfile -e "$PAYLOAD" "$STAGE"

for required in .env encryption.key service-account-key.json docker-compose.yml scripts/deploy-zip.sh scripts/compose-service.sh; do
    [[ -s "$STAGE/$required" ]] || die "release is missing $required"
done

install -d -o "$DEPLOY_USER" -g "$DEPLOY_GROUP" -m 0750 "$DEPLOY_DIR"
touch "$INSTALL_MARKER"
chown "$DEPLOY_USER:$DEPLOY_GROUP" "$INSTALL_MARKER"
cp -a "$STAGE/." "$DEPLOY_DIR/"
chown -R "$DEPLOY_USER:$DEPLOY_GROUP" "$DEPLOY_DIR"
chmod 600 "$DEPLOY_DIR/.env" "$DEPLOY_DIR/encryption.key" "$DEPLOY_DIR/service-account-key.json"

runuser -u "$DEPLOY_USER" -- env DEPLOY_DIR="$DEPLOY_DIR" \
    bash "$DEPLOY_DIR/scripts/deploy-zip.sh"

printf '\nInstallation complete on %s.\n' "$(hostnamectl --static 2>/dev/null || hostname)"
if [[ -s "$DEPLOY_DIR/public-url" ]]; then
    printf 'Dashboard link: %s\n' "$(cat "$DEPLOY_DIR/public-url")"
fi

install -d -o "$DEPLOY_USER" -g "$DEPLOY_GROUP" -m 0700 "$DEPLOY_DIR/.deploy-state"
runuser -u "$DEPLOY_USER" -- python3 -c \
    'import json,sys; print(json.dumps({"server_name":sys.argv[1],"private_ips":sys.argv[2].split(),"public_egress_ip":sys.argv[3] or None,"dashboard_url":sys.argv[4] or None},indent=2))' \
    "$(hostnamectl --static 2>/dev/null || hostname)" \
    "$(hostname -I 2>/dev/null || true)" "$PUBLIC_IP" \
    "$(cat "$DEPLOY_DIR/public-url" 2>/dev/null || true)" \
    > "$DEPLOY_DIR/.deploy-state/server-info.json"
chmod 600 "$DEPLOY_DIR/.deploy-state/server-info.json"
chown "$DEPLOY_USER:$DEPLOY_GROUP" "$DEPLOY_DIR/.deploy-state/server-info.json"

# The payload has already been installed. Remove the extra credential-bearing
# archive and its bootstrap wrapper from the server; keep the private local
# release bundle for disaster recovery.
rm -f -- "$SOURCE_DIR/payload.zip" "$SOURCE_DIR/payload.zip.sha256" \
    "$SOURCE_DIR/release-info.json" "$SOURCE_DIR/install.sh" "$INSTALL_MARKER"
