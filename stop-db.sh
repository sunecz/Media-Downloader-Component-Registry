#!/usr/bin/env bash
set -euo pipefail

source .envrc
docker compose -f docker/db/compose.yaml down
