"""The one place a UI plugs in.

The core (engine, study, pack…) never prints for itself: it calls the active
``ProgressSink``.  Swap the sink and the same code drives the console, the
Colab board or the web page.

    from . import progress
    progress.current = MySink()
"""
from __future__ import annotations

import sys
import time
from dataclasses import dataclass, field
from typing import List, Optional

from .util import NOTICES, human_size, human_time


@dataclass
class FileProgress:
    """One file on the board."""

    name: str = ""
    done: int = 0
    total: int = 0
    rate_mbps: float = 0.0
    idle_sec: float = 0.0
    paused: bool = False

    @property
    def pct(self) -> float:
        return 100.0 * self.done / self.total if self.total else 0.0


@dataclass
class BoardState:
    """Everything the board shows, already worked out."""

    head: str = ""
    files: List[FileProgress] = field(default_factory=list)
    speed_mbps: float = 0.0
    eta: str = "—"
    pause_sec: float = 0.0
    pace_mbps: float = 0.0
    got: int = 0
    total: int = 0
    notices: List[str] = field(default_factory=list)

    @property
    def pct(self) -> float:
        return 100.0 * self.got / self.total if self.total else 0.0


class ProgressSink:
    """Base class. Every method is optional — the defaults do nothing."""

    def say(self, text: str):
        print(text, flush=True)

    def board(self, state: BoardState):
        pass

    def table(self, title: str, header, rows):
        print(f"\n{title}")
        print(" | ".join(str(h) for h in header))
        for row in rows:
            print(" | ".join(str(v) for v in row))

    def line(self, text: str = ""):
        print(text, flush=True)

    def topics(self, rows):
        """Structured topic rows for a UI that wants to draw a picker (default: nothing)."""

    def files(self, rows):
        """Structured file rows for a UI that wants checkboxes and filters (default: nothing)."""

    def batches(self, rows):
        """Structured batch rows for a UI that wants a download button per batch (default: nothing)."""


class NullSink(ProgressSink):
    """Swallows everything (used by tests and by library users)."""

    def say(self, text: str):
        pass

    def table(self, title: str, header, rows):
        pass

    def line(self, text: str = ""):
        pass


class ConsoleSink(ProgressSink):
    """Plain terminal output: notices, tables, and one updating status line."""

    def __init__(self, stream=None, refresh_sec: float = 5.0):
        self.stream = stream or sys.stdout
        self.refresh_sec = refresh_sec
        self._last = 0.0
        self._width = 0

    def say(self, text: str):
        self._break()
        print(text, file=self.stream, flush=True)

    def line(self, text: str = ""):
        self._break()
        print(text, file=self.stream, flush=True)

    def table(self, title, header, rows):
        self._break()
        rows = list(rows)
        cells = [[str(c) for c in r] for r in rows]
        widths = [max([len(str(h))] + [len(r[i]) for r in cells if i < len(r)]) for i, h in enumerate(header)]
        print(f"\n{title}", file=self.stream)
        print("  ".join(str(h).ljust(w) for h, w in zip(header, widths)), file=self.stream)
        for r in cells:
            print("  ".join(c.ljust(w) for c, w in zip(r, widths)), file=self.stream)

    def board(self, state: BoardState):
        now = time.monotonic()
        if now - self._last < self.refresh_sec:
            return
        self._last = now
        parts = [f"{state.head}"]
        if state.total:
            parts.append(f"{state.pct:.1f}% {human_size(state.got)}/{human_size(state.total)}")
        parts.append(f"{state.speed_mbps:.2f} MB/s")
        if state.eta != "—":
            parts.append(f"ETA {state.eta}")
        if state.pause_sec:
            parts.append(f"Telegram pause {human_time(state.pause_sec)}")
        if state.pace_mbps:
            parts.append(f"limit {state.pace_mbps:.1f} MB/s")
        text = " | ".join(parts)
        if self.stream.isatty():
            self._width = max(self._width, len(text))
            self.stream.write("\r" + text.ljust(self._width)[: self._width])
            self.stream.flush()
        else:
            print(text, file=self.stream, flush=True)

    def _break(self):
        """End the updating status line before printing a normal line."""
        if self._width and self.stream.isatty():
            self.stream.write("\r" + " " * self._width + "\r")
            self.stream.flush()
            self._width = 0


# The sink every module talks to. Replace it with ``set_sink``.
current: ProgressSink = ConsoleSink()


def set_sink(sink: Optional[ProgressSink]) -> ProgressSink:
    """Install a UI sink and return the one that was there before."""
    global current
    old, current = current, sink or ConsoleSink()
    return old


__all__ = [
    "BoardState",
    "ConsoleSink",
    "FileProgress",
    "NOTICES",
    "NullSink",
    "ProgressSink",
    "current",
    "set_sink",
]
