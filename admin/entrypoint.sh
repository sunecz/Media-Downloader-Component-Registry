#!/usr/bin/env bash
#
# SSH entry point for the component registry admin backend.
#
# Deployed at `/opt/cr/admin/entrypoint.sh` on the server and invoked by the
# CLI via:
#
#     ssh <host> /opt/cr/admin/entrypoint.sh
#
# Bootstraps a synced `.venv` (creating/repairing it from `uv.lock` as
# needed), then hands off to `entrypoint.py`. Expects `DATABASE_URL` and
# `STORAGE_PATH` to already be in the environment (see README.md).

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &>/dev/null && pwd)"
REPO_ROOT="$(dirname "$SCRIPT_DIR")"

cd "$REPO_ROOT"

if ! command -v uv >/dev/null 2>&1; then
    export PATH="$HOME/.local/bin:$PATH"
fi
if ! command -v uv >/dev/null 2>&1; then
    python3 -m pip install --user --quiet uv
    export PATH="$HOME/.local/bin:$PATH"
fi

uv sync --frozen --inexact --no-dev --package md-component-registry-admin --quiet

exec .venv/bin/python3 "$SCRIPT_DIR/entrypoint.py"
