#!/usr/bin/env bash
set -euo pipefail

cleanup() {
    docker compose -f docker/db/compose.yaml down
}

trap cleanup EXIT

source .envrc
docker compose -f docker/db/compose.yaml up
