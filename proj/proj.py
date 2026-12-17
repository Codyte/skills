#!/usr/bin/env python3
"""Entrypoint for proj-cli."""

from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from proj_cli.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
