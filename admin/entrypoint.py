#!/usr/bin/env python3
"""
Admin backend runner.

Invoked by `entrypoint.sh`, which has already ensured a synced `.venv` and
loaded environment variables before exec'ing this file.
"""

import sys

from admin.main import run

if __name__ == "__main__":
    sys.exit(run())
