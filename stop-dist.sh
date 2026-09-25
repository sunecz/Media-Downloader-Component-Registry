#!/usr/bin/env bash
set -euo pipefail

source .envrc
docker compose -f docker/dist/compose.yaml down
