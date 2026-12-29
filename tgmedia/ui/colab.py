"""Colab / Jupyter UI: an HTML progress board and HTML tables.

The notebook cells stay tiny: they set variables and call ``colab_run``.
Importing this module never requires IPython (the display import is inside the
methods), so the HTML builders can be tested on their own.
"""
from __future__ import annotations

import html

from ..progress import BoardState, ProgressSink
from ..util import human_size, human_time

_COLOURS = {"say": "#1a73e8", "bar": "#34a853"}


def bar_html(pct, colour="#1a73e8") -> str:
    """A coloured progress bar."""
    return (
        f'<div style="background:#8883;border-radius:8px;height:12px;width:100%">'
        f'<div style="background:{colour};border-radius:8px;height:12px;width:{min(max(pct, 0), 100):.1f}%"></div></div>'
    )


def render_board(state: BoardState) -> str:
    """The whole board as one HTML string (pure function — easy to test)."""
    rows = "".join(
        f'<tr><td style="padding:7px 12px;text-align:left">{html.escape(f.name)}</td>'
        f'<td style="padding:7px 12px;width:40%">{bar_html(f.pct, "#34a853")}</td>'
        f'<td style="padding:7px 12px">{human_size(f.done)} / {human_size(f.total)}</td>'
        f'<td style="padding:7px 12px;white-space:nowrap">'
        f'{"⏳ paused" if f.paused else f"{f.rate_mbps:.1f} MB/s" if f.idle_sec <= 8 else f"💤 no data {int(f.idle_sec)}s"}</td></tr>'
        for f in state.files[:8]
    )
    pace = f" &nbsp; 🚦 limited to about {state.pace_mbps:.0f} MB/s" if state.pace_mbps else ""
    pause = f' &nbsp; <b style="color:#ea8600">⏳ Telegram pause {human_time(state.pause_sec)}</b>' if state.pause_sec else ""
    notes = "".join(f"<div>{html.escape(n)}</div>" for n in state.notices)
    return (
        f'<div style="font-family:sans-serif;border:2px solid #1a73e8;border-radius:12px;padding:14px">'
        f'<div style="font-size:17px"><b>{html.escape(state.head)}</b></div>'
        f'<div style="margin:8px 0">⚡ <b style="color:#34a853">{state.speed_mbps:.2f} MB/s</b>'
        f" &nbsp; ⏱ {state.eta} left{pause}{pace}</div>"
        f"{bar_html(state.pct)}<div>{state.pct:.1f}% — {human_size(state.got)} of {human_size(state.total)}</div>"
        f'<table style="width:100%;margin-top:8px">{rows}</table>'
        f'<div style="color:#888;margin-top:8px;font-size:12px">{notes}</div></div>'
    )


def render_table(title, header, rows) -> str:
    """A readable HTML table (pure function)."""
    cell = 'style="padding:10px 16px;border-bottom:1px solid #8884;text-align:left"'
    head = "".join(
        f'<th style="padding:10px 16px;background:#1a73e8;color:white;text-align:left">{html.escape(str(h))}</th>'
        for h in header
    )
    body = "".join(
        "<tr>" + "".join(f"<td {cell}>{html.escape(str(v))}</td>" for v in r) + "</tr>" for r in rows
    )
    return (
        f"<h3>{html.escape(title)}</h3>"
        f'<table style="border-collapse:collapse;font-size:14px;line-height:1.6"><tr>{head}</tr>{body}</table>'
    )


class ColabSink(ProgressSink):
    """Writes the board and tables into the notebook output area."""

    def __init__(self):
        self._handle = None

    def say(self, text: str):
        print(text, flush=True)

    def line(self, text: str = ""):
        print(text, flush=True)

    def board(self, state: BoardState):
        from IPython.display import HTML, display

        panel = render_board(state)
        if self._handle is None:
            self._handle = display(HTML(panel), display_id=True)
        else:
            self._handle.update(HTML(panel))

    def table(self, title, header, rows):
        from IPython.display import HTML, display

        display(HTML(render_table(title, header, list(rows))))


async def colab_login(api_id, api_hash, session_name="tg_session", phone=None):
    """Step 1 in a notebook: connect and log in (asks for the code in the cell output)."""
    from .. import session

    return await session.login_interactive(api_id, api_hash, session_name, phone)


async def colab_run(values: dict, action: str, **params):
    """Run one action from a notebook cell and return its result."""
    from .. import app, runtime, session
    from .. import settings as sm
    from ..progress import set_sink

    set_sink(ColabSink())
    api = sm.normalize(values)
    await session.connect(api["api_id"], api["api_hash"], api["session_name"])
    cfg = sm.build_config(values, require_links=action not in ("pack", "repair"))
    if action == "refresh":
        runtime.REFRESH["mode"] = "full" if params.pop("full_rescan", False) else "new"
    return await app.run_action(cfg, action, **params)
