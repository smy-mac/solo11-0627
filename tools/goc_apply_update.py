#!/usr/bin/env python3
"""Workstation command entry: apply a GOCU update to the installed GOC1.

Forwarded to ``python3 -B -m glyph_outline_container apply-update`` so the
workstation can invoke this script from any working directory.  The update
argument may be a regular file or ``-`` for unseekable stdin.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from glyph_outline_container.cli import main  # noqa: E402

if __name__ == '__main__':
    raise SystemExit(main(['apply-update', *sys.argv[1:]]))
