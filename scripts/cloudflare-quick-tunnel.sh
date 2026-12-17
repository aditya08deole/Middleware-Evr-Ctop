#!/usr/bin/env bash
set -Eeuo pipefail

DEPLOY_DIR="${DEPLOY_DIR:-/opt/ctop-middleware}"
PUBLIC_URL_FILE="$DEPLOY_DIR/public-url"

command -v cloudflared >/dev/null 2>&1 || {
    echo "cloudflared is not installed" >&2
    exit 1
}

rm -f "$PUBLIC_URL_FILE"
cloudflared tunnel --no-autoupdate --url http://127.0.0.1:8090 2>&1 |
while IFS= read -r line; do
    printf '%s\n' "$line"
    if [[ "$line" =~ (https://[[:alnum:]-]+\.trycloudflare\.com) ]]; then
        temp_file="${PUBLIC_URL_FILE}.tmp"
        printf '%s\n' "${BASH_REMATCH[1]}" > "$temp_file"
        chmod 644 "$temp_file"
        mv -f "$temp_file" "$PUBLIC_URL_FILE"
        printf 'Dashboard link saved to %s\n' "$PUBLIC_URL_FILE"
    fi
done
