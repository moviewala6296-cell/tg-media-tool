"""The debug log.

The screen shows only what the user must see (``say()``, tables, the board).
Everything else — every scanned page, every skipped file, every retry — goes
through this logger, which writes to a file and stays silent unless you ask
for it (``--debug`` or ``TGMEDIA_LOG_LEVEL=DEBUG``).
"""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

#: the one logger every module uses
log = logging.getLogger("tgmedia")

_configured = False


def configure(path: str | Path | None = None, level: str | None = None) -> logging.Logger:
    """Send the debug log to a file (and to the terminal only when asked).

    ``level`` / ``TGMEDIA_LOG_LEVEL`` sets the terminal level; the file always gets DEBUG.
    """
    global _configured
    if _configured:
        return log
    _configured = True
    log.setLevel(logging.DEBUG)
    log.propagate = False
    if path:
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            handler = logging.FileHandler(path, encoding="utf-8")
            handler.setLevel(logging.DEBUG)
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s"))
            log.addHandler(handler)
        except OSError:  # a read-only place must not stop the tool
            pass
    want = (level or os.environ.get("TGMEDIA_LOG_LEVEL") or "").upper()
    if want in ("DEBUG", "INFO", "WARNING", "ERROR"):
        console = logging.StreamHandler(sys.stderr)
        console.setLevel(getattr(logging, want))
        console.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        log.addHandler(console)
    if not log.handlers:
        log.addHandler(logging.NullHandler())
    return log


def debug(message: str, *args):
    """Detail for the log file — never shown on screen."""
    log.debug(message, *args)


def info(message: str, *args):
    log.info(message, *args)


def warning(message: str, *args):
    log.warning(message, *args)


__all__ = ["configure", "debug", "info", "log", "warning"]
