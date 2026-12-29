"""Clone: copy messages (text, media, albums) to another chat — reupload or forward."""
from __future__ import annotations

import re
import shutil
from collections import Counter
from pathlib import Path

from telethon import errors, utils

from . import runtime
from .engine import DcPool, Speed, disk_allows, download_to
from .flood import StopSession, tg_call
from .history import backup_history
from .models import format_clean_filename, media_size, message_text
from .scanner import collect, print_skips, fresh_messages
from .util import human_size, say

CAPTION_LIMIT, MESSAGE_LIMIT = 1024, 4096


async def resolve_destination(cfg, gate):
    """Return (entity, database key). Titles must match exactly, so nothing goes to the wrong chat."""
    client = runtime.require_client()
    d = cfg.clone_destination
    if not d:
        raise ValueError("⚙️ clone_destination is empty.")
    if d.lower() in ("me", "self", "saved"):
        return "me", "me"
    value = int(d) if re.fullmatch(r"-?\d+", d) else d
    try:
        entity = await tg_call(
            gate, cfg, lambda: client.get_entity(value), "destination lookup", timeout=cfg.lookup_timeout
        )
    except (ValueError, TypeError, errors.RPCError):
        dialogs = await tg_call(gate, cfg, lambda: client.get_dialogs(), "chat list")
        hits = [x.entity for x in dialogs if (getattr(x.entity, "title", "") or "").lower() == d.lower()]
        if len(hits) != 1:
            raise ValueError(f"Destination '{d}': {len(hits)} chats have that exact title. Use @username or ID.")
        entity = hits[0]
    return entity, str(utils.get_peer_id(entity))


def utf16_len(s: str) -> int:
    """Telegram counts text in UTF-16 units, not characters."""
    return len(s.encode("utf-16-le")) // 2


def compose(msg, src, cfg, keep_text=True):
    """(text, formatting) with the optional source tag; formatting offsets are shifted to match."""
    raw = message_text(msg) if keep_text else ""
    ents = list(getattr(msg, "entities", None) or []) if raw else []
    if not cfg.clone_add_tag:
        return raw, ents
    tag = f"📁 {src.title}" + (f" / {src.topic}" if src.topic else "") + ("\n" if raw else "")
    shift, moved = utf16_len(tag), []
    for e in ents:
        args = e.to_dict()
        args.pop("_")
        args["offset"] += shift
        moved.append(type(e)(**args))
    return tag + raw, moved


async def send_text(dest, text, entities, cfg, gate):
    """Send one text message (splitting off a long tag when needed)."""
    client = runtime.require_client()
    if utf16_len(text) > MESSAGE_LIMIT and cfg.clone_add_tag:  # tag + long text: send separately
        tag, _, body = text.partition("\n")
        shift = utf16_len(tag) + 1
        for e in entities:
            e.offset -= shift
        await send_text(dest, tag, [], cfg, gate)
        text = body
    # retries=0: repeating a send after a network error could post it twice
    await tg_call(
        gate, cfg, lambda: client.send_message(dest, text, formatting_entities=entities, parse_mode=None),
        "sending text", retries=0,
    )


async def send_media(dest, group, paths, cfg, gate):
    """Send one file, or one album, with its caption(s)."""
    client = runtime.require_client()
    captions = [compose(it.msg, it.src, cfg, cfg.clone_keep_caption) for it in group]
    if cfg.clone_add_tag:  # one tag per album is enough
        captions[1:] = [
            (
                message_text(it.msg) if cfg.clone_keep_caption else "",
                list(it.msg.entities or []) if cfg.clone_keep_caption else [],
            )
            for it in group[1:]
        ]
    overflow = [c for c in captions if utf16_len(c[0]) > CAPTION_LIMIT]
    captions = [("", []) if utf16_len(c[0]) > CAPTION_LIMIT else c for c in captions]
    kinds = {it.kind for it in group}
    options = {"parse_mode": None, "force_document": kinds == {"document"}, "supports_streaming": "video" in kinds}
    if len(group) == 1:
        it = group[0]
        options.update(
            caption=captions[0][0],
            formatting_entities=captions[0][1],
            voice_note=it.kind == "voice",
            video_note=bool(it.msg.video_note),
        )
        if it.msg.document:  # keeps file name, duration, sticker/GIF flags
            options["attributes"] = it.msg.document.attributes
        files = paths[0]
    else:
        options.update(caption=[c[0] for c in captions], formatting_entities=[c[1] for c in captions])
        files = paths
    await tg_call(gate, cfg, lambda: client.send_file(dest, files, **options), "uploading", retries=0)
    for text, ents in overflow:  # captions too long for this account are sent as their own message
        await send_text(dest, text, ents, cfg, gate)


def group_albums(items, cfg):
    """Items in the same album stay together, in message order."""
    groups, index = [], {}
    for it in items:
        key = (it.src.cid, it.msg.grouped_id) if cfg.clone_albums and it.kind and it.msg.grouped_id else None
        if key and key in index:
            groups[index[key]].append(it)
        else:
            if key:
                index[key] = len(groups)
            groups.append([it])
    for g in groups:
        g.sort(key=lambda it: it.msg.id)
    return groups


async def run_clone(cfg, gate, db):
    """Clone mode: reupload (download + send) or forward."""
    items, stats, _ = await collect(cfg, gate, db)
    if not items:
        print("⚠️ Nothing matched. Check the link, topic ID, ticks and filters.")
        print_skips(stats)
        return 0
    dest, key = await resolve_destination(cfg, gate)
    if key != "me" and any(it.src.cid == key for it in items):
        raise ValueError("⚠️ Source and destination are the same chat — refusing to clone into itself.")
    if cfg.remove_history_ids:
        n = sum(db.forget(cid, cfg.remove_history_ids) for cid in {i.src.cid for i in items})
        say(f"🧹 Forgot {n} history record(s). Now clear remove_history_ids.")

    todo, new_media = [], Counter()
    for it in items:
        status = db.clone_status(key, it.src.cid, it.msg.id)
        if status == "done" and it.msg.id not in cfg.redownload_ids:
            stats["already_done"] += 1
            continue
        if status == "sending":
            say(f"⚠️ #{it.msg.id} was interrupted while sending; check the destination for a duplicate.")
        if it.kind:
            if new_media[it.src.cid] >= cfg.max_media_per_chat:
                stats["postponed_count"] += 1
                continue
            new_media[it.src.cid] += 1
        todo.append(it)

    await fresh_messages(todo, cfg, gate)
    say(
        f"📤 {cfg.clone_method.upper()}: {len(todo)} message(s) → {cfg.clone_destination} "
        f"({stats['already_done']} already cloned)"
    )
    pool, sp, done, failed = DcPool(), Speed(), 0, []
    clone_tmp = cfg.clone_tmp
    try:
        for group in group_albums(todo, cfg):
            cid, mids = group[0].src.cid, [it.msg.id for it in group]
            tmp = clone_tmp / f"{cid}_{mids[0]}"
            try:
                if cfg.clone_method == "forward":
                    db.set_clone(key, cid, mids, "sending")
                    sent = await tg_call(
                        gate, cfg, lambda: runtime.client.forward_messages(dest, [it.msg for it in group]),
                        "forwarding", retries=0,
                    )
                    if any(x is None for x in (sent if isinstance(sent, list) else [sent])):
                        raise ValueError("Telegram did not forward every message")
                elif group[0].kind:
                    paths = []
                    for it in group:
                        target = tmp / str(it.msg.id) / format_clean_filename(it.msg, cfg)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        if not target.exists():
                            if not disk_allows(target, media_size(it.msg), 0):
                                raise ValueError("not enough free disk space")
                            await download_to(
                                it.msg, it.src.entity, target, cfg, gate, pool,
                                lambda d, t, m=it.msg.id: sp.record(m, d, t),
                            )
                        paths.append(str(target))
                    db.set_clone(key, cid, mids, "sending")
                    await send_media(dest, group, paths, cfg, gate)
                else:
                    db.set_clone(key, cid, mids, "sending")
                    await send_text(dest, *compose(group[0].msg, group[0].src, cfg), cfg, gate)
                db.set_clone(key, cid, mids, "done")
                shutil.rmtree(tmp, ignore_errors=True)
                done += len(group)
                print(f"✅ cloned {done}/{len(todo)}", flush=True)
                if done % 25 == 0:
                    backup_history(db, cfg)
            except errors.UnauthorizedError:
                raise StopSession("🔐 Telegram logged this session out. Run the login step again.")
            except Exception as exc:  # recorded and shown; temp files are kept for the retry
                db.set_clone(key, cid, mids, "failed")
                failed += mids
                say(f"❌ #{mids[0]}: {type(exc).__name__}: {exc}")
    finally:
        await pool.close()
    print(
        f"\n{'⚠️' if failed or stats['links_failed'] else '🏁'} CLONE SUMMARY: {done} sent | "
        f"{stats['already_done']} already cloned | {len(failed)} failed | {stats['postponed_count']} postponed"
    )
    print_skips(stats)
    return done
