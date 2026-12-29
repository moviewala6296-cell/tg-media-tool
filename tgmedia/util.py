"""Tiny helpers used everywhere: notices, sizes, times, safe file names.

No Telethon, no UI imports here — this module is safe to import anywhere.
"""
from __future__ import annotations

import math
import os
import re
from collections import deque
from pathlib import Path

# The last few notices are kept so a UI (Colab board / web page) can show them.
NOTICES: deque = deque(maxlen=6)


def say(text: str):
    """Print a notice and keep it for the progress board."""
    NOTICES.append(text)
    try:
        from . import progress

        progress.current.say(text)
    except Exception:  # a broken UI must never break a download
        print(text, flush=True)


def clear_notices():
    NOTICES.clear()


def human_size(n) -> str:
    """1536 -> '1.50 KB'. Never raises on None/''."""
    v = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if v < 1024 or unit == "TB":
            return f"{int(v)} B" if unit == "B" else f"{v:.2f} {unit}"
        v /= 1024
    return f"{v:.2f} TB"


def human_time(seconds: float) -> str:
    """95 -> '1m 35s', 3600 -> '1h 0m'."""
    s = int(math.ceil(max(0.0, float(seconds))))
    h, m = divmod(s // 60, 60)
    return f"{h}h {m}m" if h else f"{m}m {s % 60}s" if m else f"{s}s"


def safe_part(text: str, max_bytes: int = 180) -> str:
    """Make a string safe as a file/folder name (Linux limits names by BYTES)."""
    text = re.sub(r'[<>:"/\\|?*\x00-\x1F]', "_", text or "").strip(" .")
    return text.encode("utf-8")[:max_bytes].decode("utf-8", "ignore").strip(" .")


def write_atomic(path: Path, content: str) -> None:
    """Write a whole text file so a crash never leaves half of it."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def safe_cell(value) -> str:
    """Spreadsheet-safe text: a leading = + - @ would be read as a formula."""
    v = "" if value is None else str(value)
    return "'" + v if v and v[0] in "=+-@" else v


def free_name(path: Path) -> Path:
    """Path, or name_2.ext, name_3.ext … when it already exists."""
    n, out = 2, Path(path)
    while out.exists():
        out, n = path.with_name(f"{path.stem}_{n}{path.suffix}"), n + 1
    return out
