#!/usr/bin/env bash
set -euo pipefail

source .envrc
docker compose -f docker/common/compose.yaml down
