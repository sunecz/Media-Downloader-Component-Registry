#!/usr/bin/env bash
set -euo pipefail

source .envrc
docker compose -f docker/api/compose.yaml up
