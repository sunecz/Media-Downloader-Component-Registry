#!/usr/bin/env bash
set -euo pipefail

source .envrc
source .venv/bin/activate
alembic upgrade head
granian --interface asgi --host 0.0.0.0 --port 8000 api.app:app --reload
