#!/usr/bin/env python3
"""Publisher command entry: build a GOCU update from old/new GOC1 files.

Forwarded to ``python3 -B -m glyph_outline_container make-update`` so the
publisher can invoke this script from any working directory.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from glyph_outline_container.cli import main  # noqa: E402

if __name__ == '__main__':
    raise SystemExit(main(['make-update', *sys.argv[1:]]))
