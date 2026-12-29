#!/usr/bin/env python3
"""Start here.

    python run.py --help
    python run.py login
    python run.py serve          # web UI at http://127.0.0.1:8080

Works from any folder: the folder holding this file is put on sys.path.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from tgmedia.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
