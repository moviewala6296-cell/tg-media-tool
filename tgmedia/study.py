"""Study by topic or by message ID: numbered topics, "next N" plans, "I already have these"."""
from __future__ import annotations

import re
import time
from collections import Counter
from pathlib import Path

from . import progress as progress_mod
from . import runtime
from .batches import needs_download
from .engine import execute_downloads, trim_to_budget
from .flood import StopSession, tg_call
from .history import backup_history, open_history, summary_line
from .links import detect_source_pattern, whole_chat
from .models import (
    Item,
    category_of,
    filter_reason,
    format_clean_filename,
    media_id,
    media_kind,
    media_size,
    message_text,
)
from .scanner import (
    collect,
    get_forum_topics_map,
    output_folder,
    resolve_entity,
    topic_of,
    make_source,
)
from .settings import tweak
from .util import clear_notices, human_size, safe_part, say

UNSORTED = "Unsorted"
ICONS = {
    "video": "🎬",
    "audio": "🎧",
    "voice": "🎤",
    "document": "📄",
    "photo": "🖼️",
    "animation": "🎞️",
    "sticker": "⭐",
}


def parse_subjects(text: str) -> dict:
    """'English=english,eng; Maths=math' — only for channels without real topics."""
    out = {}
    for part in re.split(r"[;\n]+", text or ""):
        name, _, words = part.partition("=")
        if name.strip():
            out[name.strip()] = [w.strip().lower() for w in words.split(",") if w.strip()] or [name.strip().lower()]
    return out


def label_of(msg, src, rules) -> str:
    """Topic name of a message: the real forum topic, or a word match from `subjects`."""
    if src.topic:
        return src.topic
    text = f"{(msg.file.name or '') if msg.file else ''} {message_text(msg)}".lower().replace("_", " ")
    for subject, words in rules.items():
        if any(re.search(rf"(?<![^\W\d_]){re.escape(w)}(?![^\W\d_])", text) for w in words):
            return subject
    return UNSORTED


def group_topics(db, items, rules):
    """{number: (label, [items oldest first])}. A topic keeps its number on later runs."""
    groups = {}
    for it in sorted(items, key=lambda i: i.msg.id):
        groups.setdefault((it.src.cid, label_of(it.msg, it.src, rules)), []).append(it)
    numbered = {}
    for (cid, label), group in groups.items():
        row = db.conn.execute("SELECT num FROM topicnums WHERE channel_id=? AND label=?", (cid, label)).fetchone()
        if row:
            num = row[0]
        else:
            num = db.conn.execute("SELECT COALESCE(MAX(num),0)+1 FROM topicnums").fetchone()[0]
            with db.conn:
                db.conn.execute("INSERT INTO topicnums VALUES(?,?,?)", (cid, label, num))
        numbered[num] = (label, group)
    return dict(sorted(numbered.items()))


def parse_ranges(text: str):
    """'2250-2300, 2310' → [2250 … 2300, 2310]."""
    numbers = []
    for token in re.split(r"[\s,;]+", text.strip()):
        if not token:
            continue
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", token)
        if not m or (m.group(2) and int(m.group(2)) < int(m.group(1))):
            raise ValueError(f"⚙️ '{token}' is not understood. Examples: 2250-2300, 2310")
        lo, hi = int(m.group(1)), int(m.group(2) or m.group(1))
        if hi - lo > 5000:
            raise ValueError("⚙️ A range may cover at most 5000 numbers.")
        numbers += range(lo, hi + 1)
    return list(dict.fromkeys(numbers))


def parse_topic_plan(text: str, topics: dict) -> dict:
    """'1:10, 2:10, 3:14, 4:9' or '1:11-20' or '2:all' → {topic number: spec}."""
    plan = {}
    for token in re.split(r"[\s,;]+", re.sub(r"\s*([:=-])\s*", r"\1", text.strip())):
        if not token:
            continue
        m = re.fullmatch(r"(\d+)[:=](all|\d+|\d+-\d+)", token.lower())
        if not m or int(m.group(1)) not in topics:
            raise ValueError(f"⚙️ '{token}': write topic:amount, e.g. 1:10. Topic numbers: {list(topics)}")
        plan[int(m.group(1))] = m.group(2)
    if not plan:
        raise ValueError("⚙️ topic_plan is empty. Example: 1:10, 2:10, 3:14, 4:9")
    return plan


def study_row(db, it):
    """{state, file_path, delivered} for one item, as the batch code sees it."""
    row = db.get(it.src.cid, it.msg.id)
    sent = db.conn.execute(
        "SELECT delivered FROM study WHERE channel_id=? AND msg_id=?", (it.src.cid, it.msg.id)
    ).fetchone()
    return {
        "state": row["status"] if row else None,
        "file_path": (row["file_path"] if row else "") or "",
        "delivered": sent[0] if sent else None,
    }


def is_pending(db, it) -> bool:
    """True when this file still has to be downloaded."""
    return needs_download(study_row(db, it))


def pick_by_plan(db, topics, plan):
    """A number = the next N not yet done, oldest first. A range = those positions."""
    chosen = []
    for num, spec in plan.items():
        label, group = topics[num]
        if spec == "all":
            picked = [(n, it) for n, it in enumerate(group, 1) if is_pending(db, it)]
        elif "-" in spec:
            wanted = set(parse_ranges(spec))
            picked = [(n, it) for n, it in enumerate(group, 1) if n in wanted]
        else:
            picked = [(n, it) for n, it in enumerate(group, 1) if is_pending(db, it)][: int(spec)]
        if spec.isdigit() and len(picked) < int(spec):
            say(f"ℹ️ Topic {num}: only {len(picked)} file(s) left.")
        chosen += [(num, label, n, it) for n, it in picked]
    return chosen


# ---------------- 🎨 READABLE TABLES ----------------
def show_table(title, header, rows):
    """Hand a table to the active UI."""
    progress_mod.current.table(title, header, list(rows))


def show_topics(db, topics):
    """'📚 Your topics' table: numbers, kinds, counts, size."""
    rows = []
    for num, (label, group) in topics.items():
        kinds = Counter(it.kind for it in group)
        left = sum(is_pending(db, it) for it in group)
        rows.append(
            (
                num,
                label,
                "  ".join(f"{ICONS.get(k, '📦')} {v}" for k, v in kinds.items()),
                len(group),
                len(group) - left,
                left,
                human_size(sum(media_size(i.msg) for i in group)),
            )
        )
    show_table("📚 Your topics", ["No.", "Topic", "Types", "Total", "Done", "Left", "Size"], rows)
    progress_mod.current.topics([
        {
            "num": num,
            "label": label,
            "total": len(group),
            "left": sum(is_pending(db, it) for it in group),
            "size": human_size(sum(media_size(i.msg) for i in group)),
        }
        for num, (label, group) in topics.items()
    ])


#: the printed table (console / Colab) stops here; the web list gets every row
TABLE_ROWS = 500


def show_files(db, rows, title, cfg):
    """'📋 Files' table: position in topic, message ID, name, size, status."""
    out = []
    for num, label, pos, it in rows[:TABLE_ROWS]:
        status = "✅ done" if not is_pending(db, it) else "⬜ new"
        out.append(
            (
                pos,
                it.msg.id,
                f"{num}. {label}",
                f"{ICONS.get(it.kind, '📦')} {it.kind}",
                format_clean_filename(it.msg, cfg),
                human_size(media_size(it.msg)),
                status,
            )
        )
    show_table(title, ["No. in topic", "Message ID", "Topic", "Type", "File", "Size", "Status"], out)
    # the interactive list gets EVERY row: the page filters and pages through them itself
    progress_mod.current.files([
        {
            "num": num,
            "topic": label,
            "pos": pos,
            "msg_id": it.msg.id,
            "kind": it.kind,
            "name": format_clean_filename(it.msg, cfg),
            "size": media_size(it.msg),
            "size_text": human_size(media_size(it.msg)),
            "done": not is_pending(db, it),
        }
        for num, label, pos, it in rows
    ])
    if len(rows) > TABLE_ROWS:
        print(f"… the printed table shows the first {TABLE_ROWS} of {len(rows)} — "
              "the web page lists them all (filter by topic or type there).")


# ---------------- 📚 THE STUDY COMMANDS ----------------
async def study(cfg, action, topic_plan="", message_ids="", subjects="", force=False):
    """Topic and message-ID actions (refresh / topics / list / download / ids / have)."""
    cfg = tweak(cfg, scan_limit=0, topic_id=0, topic_name="", run_mode="download")
    cfg = tweak(cfg, links=tuple(dict.fromkeys(map(whole_chat, cfg.links))))
    clear_notices()
    client = runtime.require_client()
    if not client.is_connected():
        await client.connect()
    db = open_history(cfg)
    say(summary_line(db))
    try:
        from .flood import FloodGate

        gate = FloodGate(cfg.pacing_sec, cfg.max_flood_wait, db)
        rules = parse_subjects(subjects)
        if action == "ids":
            ids = parse_ranges(
                ",".join(
                    re.sub(r"https?://\S+/(\d+)(\?\S*)?", r"\1", t)
                    for t in re.split(r"[\s,;]+", message_ids.strip())
                )
            )
            if not ids:
                raise ValueError("⚙️ Type message IDs, e.g. 2250-2300, 2310 (or paste post links).")
            if len(cfg.links) != 1:
                raise ValueError("⚙️ Message IDs need exactly one link in links_input.")
            kind, info = detect_source_pattern(cfg.links[0])
            entity = await resolve_entity(kind, info, cfg, gate)
            names = await get_forum_topics_map(entity, cfg, gate)
            items = []
            for start in range(0, len(ids), 100):
                part = ids[start : start + 100]
                found = await tg_call(
                    gate, cfg, lambda: client.get_messages(entity, ids=part), "reading messages",
                    timeout=cfg.lookup_timeout,
                )
                items += [
                    Item(m, make_source(entity, m, names, topic_of(m)), media_kind(m))
                    for m in found
                    if m and media_kind(m) and not filter_reason(m, cfg)
                ]
            print(f"🔢 {len(items)} file(s) found for {len(ids)} message ID(s).")
        else:
            items, stats, _ = await collect(cfg, gate, db)
            if stats["links_failed"]:
                raise ValueError("❌ The channel could not be read completely. Please run again.")
        topics = group_topics(db, items, rules)
        if action == "refresh":
            show_topics(db, topics)
            return []
        everything = [
            (num, label, pos, it)
            for num, (label, group) in topics.items()
            for pos, it in enumerate(group, 1)
        ]

        if action == "topics":
            show_topics(db, topics)
            return []
        if action == "list":
            wanted = set(parse_ranges(re.sub(r":[^,\s]*", "", topic_plan))) or set(topics)
            show_files(db, [r for r in everything if r[0] in wanted], "📋 Files", cfg)
            return []
        if action == "ids":
            chosen = everything
        else:
            chosen = pick_by_plan(db, topics, parse_topic_plan(topic_plan, topics))
        if action == "have":
            with db.conn:
                for num, label, pos, it in chosen:
                    if not db.get(it.src.cid, it.msg.id):
                        db.conn.execute(
                            "INSERT INTO history(channel_id,msg_id,file_path,size,status,ts,media_id) "
                            "VALUES(?,?,'',?,'done',?,?)",
                            (it.src.cid, it.msg.id, media_size(it.msg), int(time.time()), media_id(it.msg)),
                        )
                    db.conn.execute(
                        "UPDATE history SET status='done' WHERE channel_id=? AND msg_id=?",
                        (it.src.cid, it.msg.id),
                    )
                    db.conn.execute("INSERT OR REPLACE INTO study VALUES(?,?,'yes')", (it.src.cid, it.msg.id))
            show_files(db, chosen, f"✅ Marked {len(chosen)} file(s) as already downloaded", cfg)
            return []

        todo, keys = [], []
        for num, label, pos, it in chosen:
            if not force and not is_pending(db, it):  # never fetch a finished file twice
                continue
            folder = output_folder(
                tweak_source(it.src), cfg
            ) / f"{num:02d}_{safe_part(label, 60)}"
            if cfg.folder_layout == "by_type":
                folder /= category_of(it.msg)
            folder.mkdir(parents=True, exist_ok=True)
            it.target = db.reserve(
                it.src.cid,
                it.msg,
                it.src,
                folder / f"{pos:03d}_id{it.msg.id}_{format_clean_filename(it.msg, cfg)}"
                if action != "ids"
                else folder / f"id{it.msg.id}_{format_clean_filename(it.msg, cfg)}",
            )
            todo.append(it)
            keys.append((it.src.cid, it.msg.id))
        planned = len(todo)
        todo = trim_to_budget(todo, cfg.session_limit_bytes)
        if len(todo) < planned:
            say(f"⏸️ Per-run limit: {planned - len(todo)} file(s) wait for the next run "
                f"(session_limit_gb = {cfg.session_limit_bytes / 1_073_741_824:.1f}).")
            keys = [(it.src.cid, it.msg.id) for it in todo]
        with db.conn:
            db.conn.executemany("INSERT OR REPLACE INTO study VALUES(?,?,'pending')", keys)
        backup_history(db, cfg)
        if not todo:
            print("🎉 Nothing new to download. To repeat files, use message IDs with force_download.")
            return []
        saved, errs, _ = await execute_downloads(todo, cfg, gate, db)
        done = [r for r in chosen if not is_pending(db, r[3])]
        show_files(db, done if done else chosen, f"{'⚠️' if errs else '✅'} {len(saved)} downloaded, {len(errs)} failed", cfg)
        return saved
    except StopSession as stop:
        print(f"\n🛑 Stopped safely.\n{stop}")
        return []
    finally:
        backup_history(db, cfg)
        db.close()


def tweak_source(src):
    """The same Source, without its forum topic (topic folders are made by the plan)."""
    from dataclasses import replace

    return replace(src, topic=None)
