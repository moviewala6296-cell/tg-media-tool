"""The one shared Telethon client and the set of running tasks.

Every module that talks to Telegram does ``from . import runtime`` and uses
``runtime.client`` — one object, one session, whatever UI is driving.
"""
from __future__ import annotations

import asyncio

#: The connected TelegramClient (set by ``session.login`` / ``session.connect``).
client = None

#: Background tasks started with ``spawn`` — cancelled when a new run begins.
_RUNNING: set = set()

#: How the saved channel list is used: "saved" · "new" (check new posts) · "full" (read again).
REFRESH = {"mode": "saved"}


def spawn(coro):
    """Start a task and remember it, so a stopped run can cancel the leftovers."""
    task = asyncio.ensure_future(coro)
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)
    return task


async def cancel_running():
    """Cancel tasks left behind by a stopped earlier run."""
    leftovers = list(_RUNNING)
    for task in leftovers:
        task.cancel()
    await asyncio.gather(*leftovers, return_exceptions=True)
    return len(leftovers)


def require_client():
    """The client, or a clear error telling the user to log in first."""
    if client is None:
        raise RuntimeError("🔐 Not logged in. Run the login step first (tgmedia login / the web page's Login tab).")
    return client
