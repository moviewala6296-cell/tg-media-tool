"""Telegram Media Tool — download, archive or clone messages from chats you can access.

Layers, from the most stable to the most changed:

    settings  links  models  util          (no network, no UI)
    flood  history  texts  scanner          (Telegram reading + the database)
    engine  clone  batches  pack  study     (what actually happens)
    app  session                            (glue: one place per command)
    ui/  cli.py  console.py  colab.py  web.py   (front-ends — swap freely)

Start here:  ``python run.py --help``   ·   ``python run.py serve``
"""
from __future__ import annotations

__version__ = "3.4.0"

#: Shown by ``--version`` and in the web page footer. Bump with every change.
BUILD = "3.4.0 · 2026-12-29"


def version_line() -> str:
    """One line naming this build."""
    return f"Telegram Media Tool {BUILD}"


__all__ = ["__version__", "BUILD", "version_line"]
