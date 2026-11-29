#!/usr/bin/env python3
"""Точка входа: python run.py forecast AAPL 2026-12-15 --dry-run"""

import sys

from arena.cli import main

if __name__ == "__main__":
    sys.exit(main())
