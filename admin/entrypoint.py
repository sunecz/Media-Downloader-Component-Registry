#!/usr/bin/env python3
"""
SSH entry point for the component registry admin backend.

Deployed at `/opt/cr/admin/entrypoint.py` on the server and invoked by the
CLI via:

    ssh <host> /opt/cr/admin/entrypoint.py

Reads a framed command stream from `stdin` (`upload`, `delete`, `list`, or
`info`) and exits with the pipeline's exit code so that the CLI can detect
and report failures.
"""

import sys

from admin.main import run

if __name__ == "__main__":
    sys.exit(run())
