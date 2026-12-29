"""Login and the Telethon client.

Two ways in, same client:
  * ``login_interactive``  — asks for phone/code in the terminal (CLI);
  * ``send_code`` + ``submit_code`` — the same flow split in two steps (web page).
"""
from __future__ import annotations

import shutil
from pathlib import Path

from telethon import TelegramClient
from telethon.errors import FloodWaitError, RPCError, SessionPasswordNeededError

from . import runtime
from .util import say

#: phone + phone_code_hash between "send me a code" and "here is the code" (web login).
_PENDING: dict = {}


def _client_kwargs():
    return dict(
        request_retries=5,
        connection_retries=5,
        retry_delay=2,
        auto_reconnect=True,
        flood_sleep_threshold=0,
        receive_updates=False,
    )


def _new_client(api_id, api_hash, session_name):
    """Build a TelegramClient (does not connect yet)."""
    if not api_id or not api_hash:
        raise ValueError(
            "🔑 Not logged in: api_id and api_hash are needed — run the login step first. "
            "Get them at https://my.telegram.org → API development tools."
        )
    client = TelegramClient(str(session_name), int(api_id), str(api_hash), **_client_kwargs())
    client._raise_last_call_error = True
    return client


async def is_logged_in(client) -> bool:
    """True if this client is logged in.

    Telethon's name for this is ``is_user_authorized`` — ``is_authorized`` does not exist
    and calling it raises AttributeError.
    """
    check = getattr(client, "is_user_authorized", None) or getattr(client, "is_authorized", None)
    if check is not None:
        return bool(await check())
    try:  # very old Telethon: ask for the account instead
        return bool(await client.get_me())
    except FloodWaitError:
        return True
    except (ConnectionError, TimeoutError, OSError, RPCError):
        return False


async def already_logged_in() -> bool:
    """True if the shared client is still logged in and answering.

    The original notebook asked this before doing anything: re-running the login step
    must be a no-op while the connection is fine.
    """
    client = runtime.client
    if client is None:
        return False
    try:
        if not client.is_connected():
            await client.connect()
        return bool(await client.get_me())
    except FloodWaitError:
        return True  # connected; Telegram only asked us to slow down
    except (ConnectionError, TimeoutError, OSError, RPCError):
        return False


async def _drop_client():
    """Close the old client before a new one is made, so an old login is never left open."""
    client = runtime.client
    runtime.client = None
    if client is None:
        return
    try:
        await client.disconnect()
    except (ConnectionError, TimeoutError, OSError, RPCError):
        pass


async def connect(api_id, api_hash, session_name="tg_session") -> TelegramClient:
    """Return the shared client, connected and logged in (no prompts). Raises if not logged in."""
    if await already_logged_in():
        return runtime.client
    await _drop_client()  # the old client may be stale: close it before opening a new one
    client = _new_client(api_id, api_hash, session_name)
    await client.connect()
    runtime.client = client
    if not await is_logged_in(client):
        raise PermissionError(
            "🔐 This session is not logged in. Run the login step first "
            "(CLI: python run.py login  ·  web: the Login tab  ·  Colab: Step 1)."
        )
    return client


async def login_interactive(api_id, api_hash, session_name="tg_session", phone=None):
    """Terminal login: asks for the phone and the code only when there is no valid saved login."""
    if await already_logged_in():
        me = await runtime.client.get_me()
        return {"ok": True, "already": True, "name": _name(me)}
    await _drop_client()  # an old, unusable client is disconnected first
    client = _new_client(api_id, api_hash, session_name)
    await client.connect()
    runtime.client = client
    if await is_logged_in(client):  # a saved .session file from an earlier run
        me = await client.get_me()
        return {"ok": True, "already": True, "name": _name(me)}
    try:
        await client.start(phone=phone)  # Telethon prompts in the terminal
    except FloodWaitError as exc:
        raise RuntimeError(f"⏳ Telegram asks you to wait {exc.seconds} seconds before logging in.") from None
    me = await client.get_me()
    return {"ok": True, "already": False, "name": _name(me)}


async def login_with_session(api_id, api_hash, session_name):
    """Log in with an existing .session file: only api_id and api_hash are needed — no phone, no code.

    Raises ValueError when the file is missing, or the session is no longer logged in
    (for example a file made with a different api_id).
    """
    path = Path(str(session_name)).expanduser()
    if not str(session_name).strip():
        raise ValueError("Type the path to your .session file first.")
    if path.is_dir():
        raise ValueError(f"{path} is a folder, not a .session file.")
    if not path.exists() and not path.with_name(path.name + ".session").exists():
        raise ValueError(f"Session file not found: {path}")
    await _drop_client()
    client = _new_client(api_id, api_hash, str(path))
    await client.connect()
    runtime.client = client
    if not await is_logged_in(client):
        await _drop_client()
        raise ValueError(
            "That session file is not logged in — or it was made with a different api_id/api_hash. "
            "Use the phone login once, then this file works again."
        )
    me = await client.get_me()
    return {"ok": True, "name": _name(me), "session": str(path)}


async def send_code(api_id, api_hash, session_name, phone):
    """Step 1 of the web login: ask Telegram to send a code."""
    phone = str(phone).strip()
    if not phone:
        raise ValueError("Type your phone number with the country code, e.g. +919876543210.")
    if await already_logged_in():
        me = await runtime.client.get_me()
        return {"ok": True, "already": True, "name": _name(me)}
    client = runtime.client
    if client is None or not client.is_connected():
        await _drop_client()  # replace a dead client instead of leaving it open
        client = _new_client(api_id, api_hash, session_name)
        await client.connect()
        runtime.client = client
    sent = await client.send_code_request(phone)
    _PENDING.update(phone=phone, phone_code_hash=sent.phone_code_hash, session_name=session_name)
    return {"ok": True, "sent": True, "phone": phone}


def pending_login() -> dict:
    """What the web login is waiting for: {"phone": ..., "sent": bool}."""
    phone = _PENDING.get("phone")
    return {"phone": phone, "sent": bool(phone)}


async def submit_code(code, password=None):
    """Step 2 of the web login: the code Telegram sent (and the 2FA password if the account has one)."""
    client = runtime.client
    if client is None or not _PENDING.get("phone"):
        raise ValueError("Press 'Send code' first — then type the code Telegram sent you.")
    code = str(code or "").strip().replace(" ", "")
    try:
        await client.sign_in(phone=_PENDING["phone"], code=code, phone_code_hash=_PENDING["phone_code_hash"])
    except SessionPasswordNeededError:
        if not password:
            return {"ok": False, "needs_password": True}
        await client.sign_in(password=str(password))
    me = await client.get_me()
    _PENDING.clear()
    return {"ok": True, "name": _name(me)}


async def status() -> dict:
    """Is a client connected and logged in? Who is it?"""
    client = runtime.client
    if client is None:
        return {"connected": False, "authorized": False, "name": None}
    try:
        if not client.is_connected():
            await client.connect()
        ok = await is_logged_in(client)
        me = await client.get_me() if ok else None
        return {"connected": True, "authorized": bool(ok), "name": _name(me) if me else None}
    except (ConnectionError, TimeoutError, OSError, RPCError) as exc:
        return {"connected": False, "authorized": False, "name": None, "error": f"{type(exc).__name__}: {exc}"}


async def logout():
    """Forget the saved login (the .session file is removed)."""
    client = runtime.client
    if client is not None:
        try:
            await client.log_out()
        except (ConnectionError, RPCError):
            pass
        runtime.client = None
    return {"ok": True}


def _name(me) -> str:
    return getattr(me, "first_name", None) or getattr(me, "username", None) or "you"


def copy_session_to_drive(session_name: str, drive_dir: str):
    """Keep a copy of the .session file on Drive so a Colab reset does not log you out."""
    local = Path(f"{session_name}.session")
    if not local.exists():
        return None
    stored = Path(drive_dir) / local.name
    stored.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(local, stored)
    return stored


def restore_session_from_drive(session_name: str, drive_dir: str):
    """Put a Drive copy of the .session back in place (only when there is none locally)."""
    local = Path(f"{session_name}.session")
    stored = Path(drive_dir) / local.name
    if stored.exists() and not local.exists():
        shutil.copyfile(stored, local)
        say(f"🔐 Login restored from {stored.name}.")
        return True
    return False
