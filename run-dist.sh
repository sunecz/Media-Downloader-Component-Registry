#!/usr/bin/env bash
set -euo pipefail

cleanup() {
    docker compose -f docker/dist/compose.yaml down
}

trap cleanup EXIT

source .envrc
docker compose -f docker/dist/compose.yaml up
