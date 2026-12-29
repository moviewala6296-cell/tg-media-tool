"""Reading chats: links → chats, forum topics, history, the saved channel list.

``collect()`` is the single scan used by download, clone, batches and study.
The channel is read once and its message list is kept in the database
(``scans`` / ``scan_msgs``); later runs reuse it until you Refresh.
"""
from __future__ import annotations

import asyncio
import re
import time
from collections import Counter
from pathlib import Path

from telethon import errors, utils
from telethon.extensions import BinaryReader
from telethon.tl import types
from telethon.tl.functions.messages import GetForumTopicsRequest

from . import runtime
from .logs import debug as log_debug
from .flood import FLOOD_ERRORS, TRANSIENT_ERRORS, StopSession, handle_flood, tg_call
from .links import detect_source_pattern, whole_chat
from .models import (
    Item,
    Source,
    filter_reason,
    media_kind,
    media_size,
    message_text,
    category_of,
)
from .texts import export_texts, text_record
from .util import human_size, safe_part, say


# ---------------- 🧭 CHATS & TOPICS ----------------
async def resolve_entity(kind, info, cfg, gate):
    """Turn a parsed link into a Telegram chat object."""
    client = runtime.require_client()

    async def lookup(value):
        return await tg_call(gate, cfg, lambda: client.get_entity(value), "chat lookup", timeout=cfg.lookup_timeout)

    if "entity" in info:
        return await lookup(info["entity"])
    raw, channel = info.get("raw_id"), info.get("channel_id")
    if raw is not None and str(raw).startswith("-100"):
        channel = int(str(raw)[4:])
    candidates = [types.PeerChannel(channel)] if channel else [raw, abs(raw)]
    for cand in candidates:
        try:
            return await lookup(cand)
        except (ValueError, TypeError, errors.RPCError):
            continue
    # Not in the session cache yet: search your chat list.
    want = {channel} if channel else {raw, abs(raw)}
    for d in await tg_call(gate, cfg, lambda: client.get_dialogs(), "chat list"):
        if d.id in want or getattr(d.entity, "id", None) in want:
            return d.entity
    raise ValueError(f"Chat {channel or raw} not found. Is this account a member?")


async def get_forum_topics_map(entity, cfg, gate) -> dict:
    """{topic_id: folder-safe title} for forum groups; {} for other chats."""
    if not getattr(entity, "forum", False):
        return {}
    client = runtime.require_client()
    topics, offset_date, offset_id, offset_topic = {}, None, 0, 0
    try:
        for _ in range(100):
            res = await tg_call(
                gate,
                cfg,
                lambda: client(
                    GetForumTopicsRequest(
                        peer=entity,
                        offset_date=offset_date,
                        offset_id=offset_id,
                        offset_topic=offset_topic,
                        limit=100,
                    )
                ),
                "topic list",
                timeout=cfg.lookup_timeout,
            )
            batch = list(res.topics or [])
            for t in batch:
                if getattr(t, "title", None):
                    name = safe_part(re.sub(r"\s+", "_", t.title), 80) or f"topic_{t.id}"
                    if name in topics.values():
                        name = f"{name}_{t.id}"
                    topics[int(t.id)] = name
            if len(batch) < 100:
                break
            last = batch[-1]
            offset_topic, offset_id = last.id, getattr(last, "top_message", 0)
            offset_date = next((m.date for m in res.messages if m.id == offset_id), None)
    except (errors.RPCError, *TRANSIENT_ERRORS) as exc:
        say(f"⚠️ Topic names unavailable ({type(exc).__name__}); using numbers instead.")
    return topics


def topic_of(msg):
    """Forum topic ID of a message (None = General topic or not a forum)."""
    rep = getattr(msg, "reply_to", None)
    if not rep or not getattr(rep, "forum_topic", False):
        return None
    return rep.reply_to_top_id or rep.reply_to_msg_id


def make_source(entity, msg, topics, topic_id, fallback_topic=None) -> Source:
    """Source row (chat + topic) for one message."""
    title = getattr(entity, "title", None) or getattr(entity, "first_name", None) or "chat"
    uname = safe_part(getattr(entity, "username", None) or title, 100) or "chat"
    topic = (topics.get(topic_id) or fallback_topic or f"topic_{topic_id}") if topic_id else None
    return Source(str(msg.chat_id), entity, title, uname, topic_id, topic)


async def iter_history(entity, cfg, gate, start=0, **kwargs):
    """Newest-to-oldest history that survives FloodWaits and network drops."""
    client = runtime.require_client()
    offset_id, seen, attempt = start, 0, 0
    while True:
        await gate.wait()
        limit = cfg.scan_limit - seen if cfg.scan_limit else None
        if limit is not None and limit <= 0:
            return
        try:
            async for msg in client.iter_messages(entity, limit=limit, offset_id=offset_id, **kwargs):
                offset_id, seen, attempt = msg.id, seen + 1, 0
                yield msg
            return
        except FLOOD_ERRORS as exc:
            handle_flood(gate, exc, "reading history")
        except TRANSIENT_ERRORS as exc:
            attempt += 1
            if attempt > cfg.max_retries:
                raise
            say(f"🔁 History interrupted ({type(exc).__name__}), continuing from #{offset_id}.")
            await asyncio.sleep(min(2**attempt, 20))


def server_filter(cfg):
    """Let Telegram pre-filter only when it cannot hide anything that was asked for."""
    if cfg.text or cfg.captions:
        return None
    if cfg.kinds == {"photo"}:
        return types.InputMessagesFilterPhotos()
    return None


async def fetch_post(entity, msg_id, cfg, gate):
    """The linked post, plus the other items of its album."""
    client = runtime.require_client()
    get = lambda ids: tg_call(  # noqa: E731
        gate, cfg, lambda: client.get_messages(entity, ids=ids), "post lookup", timeout=cfg.lookup_timeout
    )
    msg = await get(msg_id)
    if not msg:
        raise ValueError(f"Message {msg_id} was not found (deleted or no access).")
    if not msg.grouped_id or not cfg.album_radius:
        return [msg]
    ids = list(range(max(1, msg_id - cfg.album_radius), msg_id + cfg.album_radius + 1))
    return [m for m in await get(ids) if m and m.grouped_id == msg.grouped_id]


async def scan_link(link, cfg, gate):
    """Yield (message, Source) for everything a link points at."""
    kind, info = detect_source_pattern(link)
    if kind == "unknown":
        raise ValueError(f"Unrecognised link: {link}  (invite links are not supported; join the chat first)")
    entity = await resolve_entity(kind, info, cfg, gate)
    need_topics = cfg.auto_separate_forums or cfg.topic_name or cfg.topic_id or "topic" in kind
    topics = await get_forum_topics_map(entity, cfg, gate) if need_topics else {}
    topic_id = cfg.topic_id
    if cfg.scan_mode == "info_only" and not topic_id:
        topic_id = info.get("topic_id", 0)

    if "msg_id" in info and not topic_id:  # a single post / album
        link_topic = info.get("topic_id")
        for msg in await fetch_post(entity, info["msg_id"], cfg, gate):
            tid = link_topic or topic_of(msg)
            src = make_source(entity, msg, topics, tid)
            if not cfg.topic_name or (src.topic and cfg.topic_name in src.topic.lower()):
                yield msg, src
        return

    if "msg_id" in info:
        say(f"ℹ️ target_topic_id={topic_id} is set, so the whole topic is scanned (not only the linked post).")
    if cfg.topic_name and not topics and not topic_id:
        raise ValueError("target_topic_name needs a forum group with readable topic names.")
    kwargs = {}
    general = topic_id == 1 and getattr(entity, "forum", False)  # "General" has no reply thread
    if topic_id and not general:
        kwargs["reply_to"] = topic_id
    elif not topic_id and (flt := server_filter(cfg)):
        kwargs["filter"] = flt
    async for msg in iter_history(entity, cfg, gate, **kwargs):
        if general and topic_of(msg) not in (None, 1):
            continue
        tid = topic_id or topic_of(msg)
        src = make_source(entity, msg, topics, tid)
        if cfg.topic_name and (not src.topic or cfg.topic_name not in src.topic.lower()):
            continue
        yield msg, src


def output_folder(src: Source, cfg):
    """The folder a chat (or its topic) is saved into."""
    out = Path(cfg.folder_template.format(username=src.folder_name, channel_id=src.cid))
    return out / src.topic if cfg.auto_separate_forums and src.topic else out


# ---------------- 🧲 SCANNER ----------------
async def collect(cfg, gate, db):
    """Scan every link once. Returns (items, stats, text folders). Text is saved while scanning."""
    items, seen, folders, stats = [], set(), set(), Counter()
    export_wanted = cfg.run_mode == "download"
    try:
        for link in cfg.links:
            log_debug("opening the list for %s", link)
            try:
                async for msg, src, cached in channel_messages(link, cfg, gate, db):
                    if (src.cid, msg.id) in seen or isinstance(msg, types.MessageService):
                        continue
                    seen.add((src.cid, msg.id))
                    stats["scanned"] += 1
                    if stats["scanned"] % 500 == 0:
                        log_debug("%s messages scanned", stats["scanned"])
                    kind, has_text = media_kind(msg), bool(message_text(msg).strip())
                    want_text = has_text and (cfg.captions if kind else cfg.text)
                    if export_wanted and want_text:
                        folder = output_folder(src, cfg)
                        label = "caption" if kind else "text"
                        stats[f"{label}_{db.save_text(text_record(msg, src, folder, label))}"] += 1
                        folders.add(str(folder))
                    if kind:
                        reason = filter_reason(msg, cfg)
                        if reason:
                            stats[f"skip: {reason}"] += 1
                        else:
                            items.append(Item(msg, src, kind, cached=cached))
                    elif has_text:
                        if not cfg.text:
                            stats["skip: text message (text not selected)"] += 1
                        elif not export_wanted:
                            items.append(Item(msg, src, None))
                    else:
                        stats["skip: no text and no file (poll, location, expired…)"] += 1
                stats["links_ok"] += 1
            except (ValueError, TypeError, OSError, errors.RPCError, asyncio.TimeoutError) as exc:
                stats["links_failed"] += 1
                say(f"❌ Could not scan {link}: {type(exc).__name__}: {exc}")
    finally:  # keep what was collected even if stopped half way
        stats["text_files"] = len(export_texts(db, folders, cfg))
    newest = cfg.download_order == "newest_first"
    items.sort(key=lambda i: (i.msg.date.timestamp() if i.msg.date else 0, i.msg.id), reverse=newest)
    return items, stats, folders


def print_skips(stats):
    """One line saying what was left out and why."""
    skips = {k[6:]: v for k, v in stats.items() if k.startswith("skip: ")}
    if skips:
        print("   Not saved:", " | ".join(f"{v} × {k}" for k, v in sorted(skips.items())))


async def run_info(cfg, gate):
    """info_only mode: count what the link holds, save nothing."""
    for link in cfg.links:
        c, total = Counter(), 0
        try:
            async for msg, src in scan_link(link, cfg, gate):
                if isinstance(msg, types.MessageService):
                    continue
                c["messages"] += 1
                kind = media_kind(msg)
                if kind:
                    c[category_of(msg)] += 1
                    c["media"] += 1
                    c["captions"] += bool(message_text(msg).strip())
                    total += media_size(msg)
                elif message_text(msg).strip():
                    c["text_only"] += 1
        except (ValueError, TypeError, errors.RPCError, asyncio.TimeoutError) as exc:
            say(f"❌ info scan ({link}): {type(exc).__name__}: {exc}")
            continue
        print(
            f"\n📊 REPORT — {link}\n   Messages: {c['messages']} | text-only: {c['text_only']} | "
            f"media: {c['media']} (with caption: {c['captions']}) | media size: {human_size(total)}"
        )
        for name in ("videos", "photos", "audio", "voice_notes", "pdfs", "documents", "animations", "stickers"):
            print(f"   {name:<12}: {c[name]}")


# ---------------- 💾 SAVED CHANNEL LIST ----------------
def wanted(msg, src, cfg) -> bool:
    """Apply the topic filters to a message from the whole-channel list."""
    if cfg.topic_name and (not src.topic or cfg.topic_name not in src.topic.lower()):
        return False
    if not cfg.topic_id:
        return True
    if cfg.topic_id == 1 and topic_of(msg) in (None, 1):  # the "General" topic
        return True
    reply = getattr(msg, "reply_to", None)
    return cfg.topic_id in (
        topic_of(msg),
        msg.id,
        getattr(reply, "reply_to_msg_id", None),
        getattr(reply, "reply_to_top_id", None),
    )


def _cache_add(db, key, msg, src):
    with db.conn:
        db.conn.execute(
            "INSERT OR REPLACE INTO scan_msgs VALUES(?,?,?,?,?,?,?)",
            (key, msg.id, bytes(msg), src.title, src.folder_name, src.topic_id, src.topic),
        )


def _cache_state(db, key, last_id, low_id, complete):
    with db.conn:
        db.conn.execute(
            "INSERT OR REPLACE INTO scans VALUES(?,?,?,?,?)",
            (key, last_id, low_id, int(complete), int(time.time())),
        )


async def channel_messages(link, cfg, gate, db):
    """Yield (message, source, from_saved_list). Telegram history is read only when needed."""
    kind, info = detect_source_pattern(link)
    if "msg_id" in info and not cfg.topic_id:  # one post link: just fetch that post
        async for msg, src in scan_link(link, cfg, gate):
            yield msg, src, False
        return
    key = whole_chat(link)  # post links share the channel's list
    with db.conn:  # lists saved by v2.4 keep working
        if not db.conn.execute("SELECT 1 FROM scans WHERE key=?", (key,)).fetchone():
            for table in ("scans", "scan_msgs"):
                db.conn.execute(f"UPDATE OR IGNORE {table} SET key=? WHERE key LIKE ?", (key, key + "|0||%"))
    if runtime.REFRESH["mode"] == "full":
        with db.conn:
            db.conn.execute("DELETE FROM scans WHERE key=?", (key,))
            db.conn.execute("DELETE FROM scan_msgs WHERE key=?", (key,))
    state = db.conn.execute("SELECT * FROM scans WHERE key=?", (key,)).fetchone()
    complete = bool(state and state["complete"])

    if not complete or runtime.REFRESH["mode"] == "new":
        entity = await resolve_entity(kind, info, cfg, gate)
        topics = await get_forum_topics_map(entity, cfg, gate)
        kwargs = {}
        last, low = (state["last_id"], state["low_id"]) if state else (0, 0)
        if complete:
            kwargs["min_id"] = last
            say("🔄 Checking for new posts…")
        else:
            kwargs["start"] = low
            if state is None:
                say(f"📡 No saved list for this channel in {db.path} yet — reading it once now.")
            else:
                say(f"📡 The saved list was never finished (stopped at #{low}) — continuing from there.")
        newest, count = last, 0
        async for msg in iter_history(entity, cfg, gate, **kwargs):
            newest, count = max(newest, msg.id), count + 1
            src = make_source(entity, msg, topics, topic_of(msg))
            if media_kind(msg):
                _cache_add(db, key, msg, src)
            if wanted(msg, src, cfg):
                yield msg, src, False
            if not complete:
                _cache_state(db, key, newest, msg.id, False)  # a stopped first scan continues from here
        _cache_state(db, key, newest, 0, True)
        say(f"💾 List saved ({count} message(s) read).")
    else:
        when = time.strftime("%d %b %H:%M", time.localtime(state["scanned_at"]))
        saved = db.conn.execute("SELECT COUNT(*) FROM scan_msgs WHERE key=?", (key,)).fetchone()[0]
        say(f"💾 Using the saved list from {when} UTC ({saved} messages). "
            "Use Refresh (check new posts) when new lectures are posted.")

    rows = db.conn.execute("SELECT * FROM scan_msgs WHERE key=? ORDER BY msg_id DESC", (key,)).fetchall()
    for r in rows:  # collect() ignores ones already yielded
        msg = BinaryReader(r["data"]).tgread_object()
        src = Source(str(msg.chat_id), None, r["title"], r["folder"], r["topic_id"], r["topic"])
        if wanted(msg, src, cfg):
            yield msg, src, True


async def fresh_messages(todo, cfg, gate):
    """Just before downloading: re-read only the chosen messages (100 per request) for current file links."""
    client = runtime.require_client()
    old = [it for it in todo if it.cached]
    if not old:
        return
    entities = {}
    for link in cfg.links:
        kind, info = detect_source_pattern(link)
        entity = await resolve_entity(kind, info, cfg, gate)
        for chat_id in {it.src.cid for it in old}:
            mine = [it for it in old if it.src.cid == chat_id and it.src.entity is None]
            if not mine:
                continue
            probe = await tg_call(
                gate, cfg, lambda: client.get_messages(entity, ids=mine[0].msg.id), "checking channel",
                timeout=cfg.lookup_timeout,
            )
            if probe and str(probe.chat_id) == chat_id:
                entities[chat_id] = entity
    for chat_id, entity in entities.items():
        group = [it for it in old if it.src.cid == chat_id]
        for start in range(0, len(group), 100):
            part = group[start : start + 100]
            found = await tg_call(
                gate, cfg, lambda: client.get_messages(entity, ids=[i.msg.id for i in part]),
                "reading chosen messages", timeout=cfg.lookup_timeout,
            )
            for it, msg in zip(part, found):
                it.src.entity, it.cached = entity, False
                if msg and media_kind(msg) == it.kind:
                    it.msg = msg
    missing = [it.msg.id for it in todo if it.src.entity is None]
    if missing:
        raise ValueError(f"❌ Could not reach the channel for messages {missing[:10]}. Refresh the list.")
