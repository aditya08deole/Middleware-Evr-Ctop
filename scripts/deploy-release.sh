#!/usr/bin/env bash
#
# Transactionally deploy one verified GitHub commit from an Actions checkout.
# On any deployment failure, restore the prior application tree and image.
# A failed commit SHA is blocked from automatic retries until a newer commit
# is available. A deliberate workflow_dispatch can opt into retrying it.
#
# Usage: scripts/deploy-release.sh SOURCE_DIR DEPLOY_DIR COMMIT_SHA

set -Eeuo pipefail

SOURCE_DIR="${1:?usage: deploy-release.sh SOURCE_DIR DEPLOY_DIR COMMIT_SHA}"
DEPLOY_DIR="${2:?usage: deploy-release.sh SOURCE_DIR DEPLOY_DIR COMMIT_SHA}"
RELEASE_SHA="${3:?usage: deploy-release.sh SOURCE_DIR DEPLOY_DIR COMMIT_SHA}"
ALLOW_FAILED_RETRY="${ALLOW_FAILED_RETRY:-false}"
IMAGE_NAME="ctop-middleware"

if [[ ! "$RELEASE_SHA" =~ ^[0-9a-f]{40}$ ]]; then
    echo "Invalid release SHA; expected 40 lowercase hexadecimal characters." >&2
    exit 2
fi

SOURCE_DIR="$(realpath "$SOURCE_DIR")"
DEPLOY_DIR="$(realpath "$DEPLOY_DIR")"
if [[ "$SOURCE_DIR" == "$DEPLOY_DIR" || "$SOURCE_DIR" == "$DEPLOY_DIR"/* || "$DEPLOY_DIR" == "$SOURCE_DIR"/* ]]; then
    echo "Source and deployment directories must be separate, non-nested directories." >&2
    exit 2
fi
if [[ "$(id -u)" -eq 0 ]]; then
    echo "Run this script as the deployment user, without sudo." >&2
    exit 2
fi
if ! command -v python3 >/dev/null || ! command -v flock >/dev/null; then
    echo "python3 and flock are required. Install Python 3 and util-linux first." >&2
    exit 2
fi

for path in .env encryption.key service-account-key.json; do
    if [[ ! -s "$DEPLOY_DIR/$path" || -d "$DEPLOY_DIR/$path" ]]; then
        echo "Required deployment file is missing or invalid: $DEPLOY_DIR/$path" >&2
        exit 2
    fi
done

STATE_DIR="$DEPLOY_DIR/.deploy-state"
SNAPSHOT_ROOT="${DEPLOY_DIR}.rollback"
mkdir -p "$STATE_DIR" "$SNAPSHOT_ROOT"
chmod 700 "$STATE_DIR" "$SNAPSHOT_ROOT"
exec 9>"$STATE_DIR/deploy.lock"
if ! flock -n 9; then
    echo "Another deployment is active; this run is a no-op."
    exit 0
fi

FAILED_MARKER="$STATE_DIR/failed-$RELEASE_SHA"
NEEDS_RECOVERY="$STATE_DIR/needs-manual-recovery"
CURRENT_TAG="$(cat "$STATE_DIR/current-tag" 2>/dev/null || true)"
if [[ -e "$NEEDS_RECOVERY" ]]; then
    echo "A previous rollback did not recover cleanly; manual server recovery is required before another deploy." >&2
    exit 2
fi
if [[ "$CURRENT_TAG" == "$RELEASE_SHA" ]]; then
    echo "Commit $RELEASE_SHA is already deployed; no action needed."
    exit 0
fi
if [[ -e "$FAILED_MARKER" && "$ALLOW_FAILED_RETRY" != "true" ]]; then
    echo "Commit $RELEASE_SHA previously failed deployment and is blocked from automatic retry."
    echo "Push a new commit after fixing it, or explicitly request a manual retry."
    exit 0
fi

SYNC_TOOL="$SOURCE_DIR/scripts/sync_deployment_tree.py"
if [[ ! -s "$SYNC_TOOL" ]]; then
    echo "Release tree synchronizer is missing: $SYNC_TOOL" >&2
    exit 2
fi

PREVIOUS_TAG="$(cd "$DEPLOY_DIR" && docker compose ps \
    --format '{{.Image}}' middleware 2>/dev/null | head -n 1 || true)"
PREVIOUS_TAG="${PREVIOUS_TAG##*:}"
if [[ -z "$PREVIOUS_TAG" || "$PREVIOUS_TAG" == "$IMAGE_NAME" ]]; then
    PREVIOUS_TAG="$CURRENT_TAG"
fi
if [[ -n "$PREVIOUS_TAG" ]] && ! docker image inspect "$IMAGE_NAME:$PREVIOUS_TAG" >/dev/null 2>&1; then
    echo "Recorded previous image $IMAGE_NAME:$PREVIOUS_TAG is missing; refusing an update without a rollback image." >&2
    exit 2
fi

SNAPSHOT="$SNAPSHOT_ROOT/$RELEASE_SHA.$(date -u +%Y%m%dT%H%M%SZ).before"
if [[ -e "$SNAPSHOT" ]]; then
    echo "Release snapshot path already exists; refusing to overwrite it." >&2
    exit 2
fi
mkdir -m 700 "$SNAPSHOT"
if ! python3 "$SYNC_TOOL" "$DEPLOY_DIR" "$SNAPSHOT"; then
    rm -rf -- "$SNAPSHOT"
    echo "Could not snapshot the current application tree; deployment cancelled." >&2
    exit 1
fi
mkdir -p "$SNAPSHOT/scripts"
cp "$SYNC_TOOL" "$SNAPSHOT/scripts/sync_deployment_tree.py"
# Keep the boot guard and its deploy-time bypass when restoring a ZIP-era
# source tree that predates these rollback safeguards.
cp "$SOURCE_DIR/scripts/preflight.sh" "$SNAPSHOT/scripts/preflight.sh"
cp "$SOURCE_DIR/scripts/deploy.sh" "$SNAPSHOT/scripts/deploy.sh"
cp "$SOURCE_DIR/scripts/check_telemetry_readiness.py" \
    "$SNAPSHOT/scripts/check_telemetry_readiness.py"

restore_previous_release() {
    local reason="$1"
    ROLLBACK_ACTIVE=0
    echo "Deployment of $RELEASE_SHA failed: $reason" >&2
    echo "Restoring the previous application files and image..." >&2

    local rollback_ok=1
    if [[ -n "$PREVIOUS_TAG" ]]; then
        printf '%s\n' "$PREVIOUS_TAG" > "$STATE_DIR/current-tag" || rollback_ok=0
    else
        rm -f "$STATE_DIR/current-tag" || rollback_ok=0
    fi
    if ! python3 "$SYNC_TOOL" "$SNAPSHOT" "$DEPLOY_DIR"; then
        echo "CRITICAL: restoring the previous source tree failed." >&2
        rollback_ok=0
    fi
    chmod 600 "$DEPLOY_DIR/.env" "$DEPLOY_DIR/encryption.key" \
        "$DEPLOY_DIR/service-account-key.json" 2>/dev/null || rollback_ok=0

    if [[ -n "$PREVIOUS_TAG" ]]; then
        if ! (cd "$DEPLOY_DIR" && IMAGE_TAG="$PREVIOUS_TAG" \
            docker compose up -d --remove-orphans); then
            echo "CRITICAL: the previous image could not be started." >&2
            rollback_ok=0
        elif ! curl --fail --silent --show-error --retry 20 \
            --retry-delay 3 --retry-connrefused \
            http://127.0.0.1:8090/health >/dev/null; then
            echo "CRITICAL: the previous release did not recover health." >&2
            rollback_ok=0
        elif ! curl --fail --silent --show-error --location \
            http://127.0.0.1:8090/ >/dev/null; then
            echo "CRITICAL: the previous dashboard route did not recover." >&2
            rollback_ok=0
        else
            printf '%s\n' "$PREVIOUS_TAG" > "$STATE_DIR/current-tag"
            rm -f "$STATE_DIR/blocked-start"
            echo "Previous release $PREVIOUS_TAG is healthy again."
        fi
    else
        echo "No previous stable image exists (first deployment); stopping the failed candidate." >&2
        (cd "$DEPLOY_DIR" && docker compose down --remove-orphans) || rollback_ok=0
        rm -f "$STATE_DIR/current-tag"
        : > "$STATE_DIR/blocked-start"
        chmod 600 "$STATE_DIR/blocked-start"
    fi

    printf 'failed_at=%s\nreason=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
        "$reason" > "$FAILED_MARKER"
    chmod 600 "$FAILED_MARKER"
    if [[ "$rollback_ok" -eq 1 ]]; then
        if [[ -n "$PREVIOUS_TAG" ]]; then
            printf 'rollback=healthy\n' >> "$FAILED_MARKER"
        else
            printf 'rollback=no-previous-stable-image\n' >> "$FAILED_MARKER"
        fi
        echo "Failed commit recorded; it will not be automatically redeployed." >&2
        rm -rf -- "$SNAPSHOT"
    else
        printf 'rollback=failed\n' >> "$FAILED_MARKER"
        : > "$STATE_DIR/blocked-start"
        chmod 600 "$STATE_DIR/blocked-start"
        printf 'failed_sha=%s\nsnapshot=%s\n' "$RELEASE_SHA" "$SNAPSHOT" \
            > "$NEEDS_RECOVERY"
        chmod 600 "$NEEDS_RECOVERY"
        echo "CRITICAL: rollback was not fully healthy. Manual intervention is required." >&2
        echo "Previous source snapshot retained at: $SNAPSHOT" >&2
    fi
    return 1
}

ROLLBACK_ACTIVE=1
on_exit() {
    local exit_status="$1"
    trap - EXIT
    if [[ "$exit_status" -ne 0 && "$ROLLBACK_ACTIVE" -eq 1 ]]; then
        restore_previous_release "unexpected deployment error (exit $exit_status)" || true
    fi
    exit "$exit_status"
}
trap 'on_exit "$?"' EXIT

if ! python3 "$SYNC_TOOL" "$SOURCE_DIR" "$DEPLOY_DIR"; then
    restore_previous_release "source sync failed"
    exit 1
fi
chmod 600 "$DEPLOY_DIR/.env" "$DEPLOY_DIR/encryption.key" \
    "$DEPLOY_DIR/service-account-key.json"
if ! (cd "$DEPLOY_DIR" && ALLOW_BLOCKED_START=true bash scripts/preflight.sh); then
    restore_previous_release "preflight failed"
    exit 1
fi
if ! (cd "$DEPLOY_DIR" && ALLOW_BLOCKED_START=true DEPLOY_TAG="$RELEASE_SHA" \
    bash scripts/deploy.sh --skip-tests); then
    restore_previous_release "health-gated deployment failed"
    exit 1
fi

printf '%s\n' "$RELEASE_SHA" > "$STATE_DIR/current-tag"
date -u +%Y-%m-%dT%H:%M:%SZ > "$STATE_DIR/last-deploy-at"
rm -f "$STATE_DIR/blocked-start"
ROLLBACK_ACTIVE=0
rm -rf -- "$SNAPSHOT" || echo "Warning: could not remove successful-release snapshot $SNAPSHOT." >&2
find "$STATE_DIR" -maxdepth 1 -type f -name 'failed-*' -delete || \
    echo "Warning: could not prune old failed-release markers." >&2
echo "Stable release $RELEASE_SHA deployed successfully."
