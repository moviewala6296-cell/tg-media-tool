"""Console UI: the sink the CLI uses (plain text, no dependencies)."""
from __future__ import annotations

from ..progress import ConsoleSink


class CliSink(ConsoleSink):
    """Console sink with a friendlier table: wide cells are shortened to fit."""

    def __init__(self, stream=None, refresh_sec: float = 5.0, width: int = 42):
        super().__init__(stream=stream, refresh_sec=refresh_sec)
        self.width = width

    def table(self, title, header, rows):
        rows = [[_cut(str(c), self.width) for c in r] for r in rows]
        super().table(title, header, rows)


def _cut(text: str, width: int) -> str:
    """Shorten a long cell, keeping the end (file names matter most at the end)."""
    return text if len(text) <= width else "…" + text[-(width - 1) :]


__all__ = ["CliSink"]
