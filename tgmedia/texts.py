"""Text messages and captions: save to the database, rebuild messages.txt / messages.json."""
from __future__ import annotations

import json
from pathlib import Path

from telethon import utils
from telethon.extensions import markdown as tg_markdown
from telethon.tl import types

from .models import Source, message_text
from .util import write_atomic


def text_record(msg, src: Source, folder: Path, kind: str) -> dict:
    """One row for the ``texts`` table: text, markdown, entities, links."""
    raw, entities = message_text(msg), list(getattr(msg, "entities", None) or [])
    ent_list, links = [], []
    for ent, inner in zip(entities, utils.get_inner_text(raw, entities)):  # handles emoji offsets
        item = {"type": type(ent).__name__.replace("MessageEntity", ""), "offset": ent.offset, "length": ent.length}
        url = getattr(ent, "url", None) or (inner if isinstance(ent, types.MessageEntityUrl) else None)
        if url:
            item["url"] = url
            links.append(url)
        ent_list.append(item)
    preview = getattr(getattr(msg, "media", None), "webpage", None)
    if getattr(preview, "url", None):
        links.append(preview.url)
    return {
        "channel_id": src.cid,
        "msg_id": msg.id,
        "chat_title": src.title,
        "topic_id": src.topic_id,
        "topic": src.topic,
        "date": msg.date.isoformat() if msg.date else None,
        "edit_date": msg.edit_date.isoformat() if getattr(msg, "edit_date", None) else None,
        "sender_id": getattr(msg, "sender_id", None),
        "kind": kind,
        "text": raw,
        "text_markdown": tg_markdown.unparse(raw, [e for e in entities]) if entities else raw,
        "entities": json.dumps(ent_list, ensure_ascii=False),
        "links": json.dumps(list(dict.fromkeys(links)), ensure_ascii=False),
        "grouped_id": str(msg.grouped_id) if msg.grouped_id else None,
        "folder": str(folder),
    }


def export_texts(db, folders, cfg) -> list:
    """Rebuild messages.txt / messages.json from the database (never appends, so no duplicates)."""
    written = []
    for folder in sorted(folders):
        rows = [
            dict(r)
            for r in db.conn.execute("SELECT * FROM texts WHERE folder=? ORDER BY date, channel_id, msg_id", (folder,))
        ]
        if not rows:
            continue
        out = Path(folder)
        out.mkdir(parents=True, exist_ok=True)
        for r in rows:
            r.pop("folder")
            r["entities"], r["links"] = json.loads(r["entities"]), json.loads(r["links"])
        if cfg.text_format in ("both", "json"):
            write_atomic(out / "messages.json", json.dumps(rows, ensure_ascii=False, indent=2))
            written.append(str(out / "messages.json"))
        if cfg.text_format in ("both", "txt"):
            blocks = []
            for r in rows:
                head = f"#{r['msg_id']} | {r['date']} | {r['chat_title']} ({r['channel_id']})"
                head += f" | topic: {r['topic']}" if r["topic"] else ""
                head += " | caption" if r["kind"] == "caption" else ""
                head += " | edited" if r["edit_date"] else ""
                hidden = [u for u in r["links"] if u not in r["text"]]
                tail = "\nLinks: " + " ".join(hidden) if hidden else ""
                blocks.append(f"{head}\n{r['text']}{tail}\n")
            write_atomic(out / "messages.txt", ("\n" + "-" * 60 + "\n").join(blocks))
            written.append(str(out / "messages.txt"))
    return written
