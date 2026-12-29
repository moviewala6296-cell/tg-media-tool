"""A one-off speed check: is a slow download Telegram's limit or your network?

It downloads a few megabytes ONCE (about 5 MB, at most ~6 seconds, one connection)
and reports the speed. It is a check, not a throttle: nothing is remembered and
nothing is applied to later downloads.
"""
from __future__ import annotations

import asyncio
import time

from telethon import errors
from telethon.extensions import BinaryReader

from . import runtime
from .engine import DcPool, build_file_location
from .flood import FLOOD_ERRORS, tg_call
from .links import detect_source_pattern
from .models import media_size
from .scanner import resolve_entity
from .util import human_size

#: how much / how long one check may take (kept small on purpose)
MAX_BYTES = 6 * 1_048_576
MAX_SECONDS = 6.0
CHUNK = 512 * 1024


def pick_test_message(db):
    """A message with a downloadable file, taken from the saved channel list."""
    rows = db.conn.execute(
        "SELECT data FROM scan_msgs ORDER BY msg_id DESC LIMIT 200"
    ).fetchall()
    for row in rows:
        try:
            msg = BinaryReader(row["data"]).tgread_object()
        except Exception:  # a damaged cache row must not stop the check
            continue
        if getattr(msg, "file", None) and media_size(msg) >= 1_048_576 and getattr(msg, "document", None):
            return msg
    return None


async def refresh_message(msg, cfg, gate):
    """Re-read the test message so its file reference is current — they expire after a while."""
    client = runtime.require_client()
    if not cfg.links:
        return msg
    try:
        kind, info = detect_source_pattern(cfg.links[0])
        entity = await resolve_entity(kind, info, cfg, gate)
        fresh = await tg_call(
            gate, cfg, lambda: client.get_messages(entity, ids=msg.id), "refreshing the test file",
            timeout=cfg.lookup_timeout,
        )
    except Exception:  # a refresh that fails must not hide the check itself
        return msg
    return fresh if fresh and media_size(fresh) > 0 else msg


async def measure(msg, gate, cfg, budget_bytes=MAX_BYTES, budget_seconds=MAX_SECONDS) -> dict:
    """Read chunks of one file until the small budget runs out; return what was measured."""
    client = runtime.require_client()
    location, dc = build_file_location(msg)
    total = media_size(msg)
    started = time.monotonic()
    got, chunks, flood = 0, 0, 0.0
    offset = 0
    active_dc, pool = [dc or client.session.dc_id], DcPool()
    try:
        while got < budget_bytes and offset < total and time.monotonic() - started < budget_seconds:
            await gate.wait(paced=False)
            request = types_get_file(location, offset, CHUNK)
            try:
                if active_dc[0] == client.session.dc_id:
                    result = await asyncio.wait_for(client(request), cfg.request_timeout)
                else:
                    sender = await pool.sender(active_dc[0])
                    result = await asyncio.wait_for(sender.send(request), cfg.request_timeout)
            except errors.FileMigrateError as exc:  # the file lives on another data centre
                active_dc[0] = exc.new_dc
                continue
            except errors.FloodPremiumWaitError as exc:  # Telegram's non-Premium download limit
                flood = float(getattr(exc, "seconds", 0) or 0)
                break
            except FLOOD_ERRORS as exc:
                flood = float(getattr(exc, "seconds", 0) or 0)
                break
            data = getattr(result, "bytes", b"")
            if not data:
                break
            got += len(data)
            chunks += 1
            offset += len(data)
    finally:
        await pool.close()
    elapsed = max(time.monotonic() - started, 0.001)
    return {
        "bytes": got,
        "seconds": elapsed,
        "mbps": got / 1_048_576 / elapsed,
        "chunks": chunks,
        "flood_wait": flood,
        "file_size": total,
        "dc": dc,
    }


async def measure_with_refresh(msg, gate, cfg):
    """measure(), refreshing the message once if its file reference has expired."""
    try:
        return await measure(msg, gate, cfg)
    except (errors.FileReferenceExpiredError, errors.FileReferenceInvalidError):
        msg = await refresh_message(msg, cfg, gate)
        return await measure(msg, gate, cfg)


def types_get_file(location, offset, limit):
    """Build a GetFileRequest (kept in one place so the test can fake it)."""
    from telethon.tl.functions.upload import GetFileRequest

    return GetFileRequest(location=location, offset=offset, limit=limit)


async def latency_ms(gate, cfg) -> float:
    """Round-trip time of one tiny API call, in milliseconds."""
    client = runtime.require_client()
    started = time.monotonic()
    await tg_call(gate, cfg, lambda: client.get_me(), "latency check", timeout=cfg.lookup_timeout)
    return (time.monotonic() - started) * 1000


def verdict(result: dict, ping: float, limit_mb: float = 0.0) -> list:
    """Plain words: is the slowness Telegram's limit, your network, or your own setting?"""
    speed = result["mbps"]
    lines = []
    if limit_mb:
        lines.append(
            f"🚦 Your own limit is on: max_speed_mb = {limit_mb} MB/s. "
            "Set it to 0 if you did not mean to cap the speed."
        )
    if result["flood_wait"]:
        lines.append(
            f"⏳ Telegram asked to wait {result['flood_wait']:.0f}s in the middle of the check — "
            "this is Telegram's speed limit for a non-Premium account."
        )
    elif speed < 1.0:
        lines.append(
            "🐢 Under 1 MB/s with no Telegram pause: most likely your network / ISP, "
            "or Telegram throttling this account's downloads."
        )
    elif speed < 5.0:
        lines.append("🙂 Moderate speed, no Telegram pause — normal for many connections.")
    else:
        lines.append("⚡ Good speed and no Telegram pause — the link to Telegram is fine.")
    if ping > 800:
        lines.append(f"📡 Round-trip time is high ({ping:.0f} ms) — the network path itself is slow.")
    lines.append(
        "ℹ️ This was a single short check (one connection, a few MB). Nothing was changed or remembered."
    )
    return lines


async def check_speed(cfg, gate, db, say=None) -> dict:
    """Run the check and print a short report. Returns the measured numbers."""
    client = runtime.require_client()
    if not client.is_connected():
        await client.connect()
    say = say or (lambda text: print(text, flush=True))
    msg = pick_test_message(db)
    if msg is None:
        raise ValueError(
            "No file to test with yet — run 📚 Show my topics once (it saves the channel list), then try again."
        )
    say(f"⏱ Checking the download speed once ({human_size(min(MAX_BYTES, media_size(msg)))} of one file, "
        f"up to {MAX_SECONDS:.0f}s, one connection)…")
    msg = await refresh_message(msg, cfg, gate)      # the saved list holds an old file reference
    ping = await latency_ms(gate, cfg)
    result = await measure_with_refresh(msg, gate, cfg)
    say(f"📶 Measured: {result['mbps']:.2f} MB/s "
        f"({human_size(result['bytes'])} in {result['seconds']:.1f}s, {result['chunks']} request(s)) · "
        f"round-trip {ping:.0f} ms")
    for line in verdict(result, ping, cfg.max_speed_mb):
        say(line)
    return {**result, "ping_ms": ping}
