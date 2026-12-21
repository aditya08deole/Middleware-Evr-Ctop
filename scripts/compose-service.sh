#!/usr/bin/env bash
# Start or reload the exact image that passed deployment readiness.
set -Eeuo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

case "${1:-}" in
    up)
        tag=local
        if [[ -e .deploy-state/current-tag ]]; then
            tag=$(<.deploy-state/current-tag)
            if [[ ! "$tag" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]]; then
                echo "Invalid image tag in .deploy-state/current-tag; refusing to start." >&2
                exit 1
            fi
            if ! docker image inspect "ctop-middleware:$tag" >/dev/null 2>&1; then
                echo "The verified image ctop-middleware:$tag is missing; run the deploy script." >&2
                exit 1
            fi
            IMAGE_TAG="$tag" exec docker compose up -d --remove-orphans --no-build --pull never
        fi
        IMAGE_TAG="$tag" exec docker compose up -d --remove-orphans
        ;;
    down)
        exec docker compose down
        ;;
    *)
        echo "Usage: scripts/compose-service.sh up|down" >&2
        exit 2
        ;;
esac
