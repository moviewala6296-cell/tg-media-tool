"""Front-ends. All three drive the same core through ``app.run_action``.

    console.py  plain terminal output (used by the CLI)
    colab.py    HTML board + tables inside a Colab/Jupyter notebook
    web.py      a local web page (standard library only — no extra install)
"""
from __future__ import annotations

NAMES = ("console", "colab", "web")


def get(name: str):
    """Import a UI module by name ('console' | 'colab' | 'web')."""
    if name not in NAMES:
        raise ValueError(f"Unknown UI {name!r}. Choose one of {NAMES}.")
    from importlib import import_module

    return import_module(f"{__name__}.{name}")


__all__ = ["NAMES", "get"]
