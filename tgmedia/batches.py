"""Batches and short codes: C1-B03-0147 = chat/topic 1, batch 3, file 147.

Files are planned into ~batch_gb batches; each file gets a permanent code and
``index.csv`` says which code is which lecture.
"""
from __future__ import annotations

import csv
import re
import shutil

from . import progress as progress_mod
from .engine import execute_downloads, trim_to_budget
from .history import backup_history
from .links import whole_chat
from .models import category_of, format_clean_filename, media_id, media_size
from .scanner import collect
from .settings import tweak
from .util import human_size, safe_cell, say


def batch_root(cfg):
    """Folder that holds one sub-folder per batch."""
    return cfg.batch_root


def code_of(row) -> str:
    """The short code of a catalogue row: C1-B03-0147."""
    return f"C{row['num']}-B{row['batch']:02d}-{row['seq']:04d}"


def source_number(db, src) -> int:
    """The permanent number of a chat/topic (C1, C2 …)."""
    key = (src.cid, src.topic_id or 0)
    row = db.conn.execute("SELECT num FROM sources WHERE channel_id=? AND topic_key=?", key).fetchone()
    if row:
        return row[0]
    num = db.conn.execute("SELECT COALESCE(MAX(num),0)+1 FROM sources").fetchone()[0]
    with db.conn:
        db.conn.execute("INSERT INTO sources VALUES(?,?,?,?,?)", (*key, num, src.title, src.topic))
    return num


def assign_codes(db, items, cfg):
    """Give new files a permanent code and batch. Existing codes never change once a file is downloaded."""
    groups = {}
    for it in items:
        groups.setdefault(source_number(db, it.src), []).append(it)
    for num, group in groups.items():
        rows = {(r["channel_id"], r["msg_id"]) for r in db.conn.execute("SELECT * FROM catalog WHERE num=?", (num,))}
        used = db.conn.execute(
            "SELECT 1 FROM catalog c JOIN history h USING(channel_id, msg_id) WHERE c.num=? AND h.status='done'", (num,)
        ).fetchone()
        new = [it for it in group if (it.src.cid, it.msg.id) not in rows]
        changed_size = db.get_meta(f"batch_bytes_{num}") not in (None, str(cfg.batch_bytes))
        if not used and (new or changed_size):  # nothing downloaded yet: safe to plan from scratch
            with db.conn:
                db.conn.execute("DELETE FROM catalog WHERE num=?", (num,))
            new = group
        if not new:
            continue
        db.set_meta(f"batch_bytes_{num}", cfg.batch_bytes)
        seq, batch = db.conn.execute(
            "SELECT COALESCE(MAX(seq),0), COALESCE(MAX(batch),0) FROM catalog WHERE num=?", (num,)
        ).fetchone()
        batch, filled = batch + 1, 0
        with db.conn:
            for it in sorted(new, key=lambda i: i.msg.id):
                size = media_size(it.msg)
                if filled and filled + size > cfg.batch_bytes:
                    batch, filled = batch + 1, 0
                seq, filled = seq + 1, filled + size
                db.conn.execute(
                    "INSERT OR REPLACE INTO catalog VALUES(?,?,?,?,?,?,?,NULL)",
                    (it.src.cid, it.msg.id, num, seq, batch, format_clean_filename(it.msg, cfg), size),
                )


def catalog_rows(db):
    """Every catalogued file with its state, path and last error."""
    return db.conn.execute(
        """SELECT c.*, s.title, s.topic, h.status AS state, h.file_path, h.media_id,
        f.error FROM catalog c JOIN sources s ON s.num=c.num
        LEFT JOIN history h ON h.channel_id=c.channel_id AND h.msg_id=c.msg_id
        LEFT JOIN failures f ON f.channel_id=c.channel_id AND f.msg_id=c.msg_id
        ORDER BY c.num, c.batch, c.seq"""
    ).fetchall()


def parse_selection(db, batches: str, files: str):
    """'3, 5-7, C2-1' and 'C1-0147' → catalog rows. Unknown entries are reported, never ignored."""
    rows, chosen = catalog_rows(db), {}
    for token in re.split(r"[\s,;]+", str(batches).strip().upper()):
        if not token:
            continue
        m = re.fullmatch(r"(?:C(\d+)-)?B?(\d+)(?:-B?(\d+))?", token)
        if not m:
            raise ValueError(f"⚙️ batches: '{token}' is not understood. Examples: 3   5-7   C2-1")
        num, lo, hi = m.group(1), int(m.group(2)), int(m.group(3) or m.group(2))
        hits = [r for r in rows if lo <= r["batch"] <= hi and (not num or r["num"] == int(num))]
        if not hits:
            raise ValueError(f"⚙️ There is no batch '{token}'. Tick plan_only to see the batches.")
        chosen.update({(r["channel_id"], r["msg_id"]): r for r in hits})
    for token in re.split(r"[\s,;]+", str(files).strip().upper()):
        if not token:
            continue
        m = re.fullmatch(r"(?:C(\d+)-)?(?:B\d+-)?(\d+)", token)
        hits = [
            r
            for r in rows
            if m and r["seq"] == int(m.group(2)) and (not m.group(1) or r["num"] == int(m.group(1)))
        ]
        if len(hits) != 1:
            raise ValueError(f"⚙️ files: '{token}' matches {len(hits)} videos. Use a code like C1-0147.")
        chosen[(hits[0]["channel_id"], hits[0]["msg_id"])] = hits[0]
    return list(chosen.values())


def needs_download(row) -> bool:
    """True when a catalogued file still has to be fetched (or was lost before delivery)."""
    if row["state"] != "done":
        return True
    # delivered: 'yes' = safe elsewhere, 'pending' = only in Colab, '/...zip' = only in that ZIP
    where = row["delivered"]
    if not where or where == "yes" or _exists(row["file_path"]):
        return False
    return where == "pending" or not _exists(where)  # Colab was reset before delivery


def _exists(path) -> bool:
    from pathlib import Path

    return bool(path) and Path(path).exists()


def batch_report(db):
    """Print one line per batch: complete / partial / not started."""
    groups = {}
    for r in catalog_rows(db):
        groups.setdefault((r["num"], r["batch"]), []).append(r)
    print("\n🗂️ BATCHES")
    structured = []
    for (num, batch), rows in groups.items():
        missing = [r for r in rows if needs_download(r)]
        state = "✅ complete" if not missing else "⬜ not started" if len(missing) == len(rows) else "🟨 partial"
        sent = sum(r["delivered"] == "yes" for r in rows)
        title = rows[0]["title"] + (f" / {rows[0]['topic']}" if rows[0]["topic"] else "")
        print(
            f"   C{num}-B{batch:02d}  {state:14s} {len(rows):4d} files {human_size(sum(r['size'] for r in rows)):>10}"
            f"  delivered {sent}/{len(rows)}  {title}"
        )
        if missing and len(missing) < len(rows):
            print(
                "        missing: "
                + ", ".join(code_of(r) for r in missing[:15])
                + (" …" if len(missing) > 15 else "")
            )
        structured.append(
            {
                "num": num,
                "batch": batch,
                "label": f"C{num}-B{batch:02d}",
                "title": title,
                "state": state.strip(),
                "files": len(rows),
                "size": human_size(sum(r["size"] for r in rows)),
                "delivered": f"{sent}/{len(rows)}",
                "missing": len(missing),
            }
        )
    progress_mod.current.batches(structured)


def write_index(db, cfg):
    """index.csv: which code is which video. Opens in Excel."""
    path = batch_root(cfg).parent / "index.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(
            ["code", "batch", "chat", "topic", "name", "size_MB", "link", "downloaded", "delivered", "error"]
        )
        for r in catalog_rows(db):
            link = f"https://t.me/c/{r['channel_id'][4:]}/{r['msg_id']}" if r["channel_id"].startswith("-100") else ""
            w.writerow(
                [
                    code_of(r),
                    f"C{r['num']}-B{r['batch']:02d}",
                    safe_cell(r["title"]),
                    safe_cell(r["topic"]),
                    safe_cell(r["name"]),
                    round(r["size"] / 1_048_576, 1),
                    link,
                    "yes" if r["state"] == "done" else "no",
                    "yes" if r["delivered"] == "yes" else "no",
                    r["error"] or "",
                ]
            )
    if cfg.drive_dir:
        cfg.drive_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, cfg.drive_dir / "index.csv")
    return path


async def run_batches(cfg, gate, db, batches="", files="", force=False, plan_only=False, batches_per_run=1,
                      forget_all=False):
    """Batch mode: plan codes for the whole chat, then download the chosen / next batch."""
    batch_root(cfg)
    # Numbering needs the complete chat, so the partial-scan limit is not used here.
    cfg = tweak(cfg, scan_limit=0, links=tuple(dict.fromkeys(map(whole_chat, cfg.links))))
    items, stats, _ = await collect(cfg, gate, db)
    if stats["links_failed"]:
        raise ValueError("❌ A link could not be scanned completely, so no batches were planned. Fix it and retry.")
    assign_codes(db, items, cfg)
    if forget_all:
        n = sum(db.forget(it.src.cid, [it.msg.id]) for it in items if it.kind)
        say(f"♻️ Redownload: forgot {n} history record(s) — every file is fetched again.")
    by_key = {(it.src.cid, it.msg.id): it for it in items}
    rows = [r for r in catalog_rows(db) if (r["channel_id"], r["msg_id"]) in by_key]

    explicit = bool(str(batches).strip() or str(files).strip())
    if plan_only:
        batch_report(db)
        print(f"\n📄 Index: {write_index(db, cfg)}")
        return []
    if explicit:
        wanted = parse_selection(db, batches, files)
        gone = [code_of(r) for r in wanted if (r["channel_id"], r["msg_id"]) not in by_key]
        if gone:
            say(f"⚠️ Not available now (deleted or unticked): {', '.join(gone[:20])}")
        wanted = [r for r in wanted if (r["channel_id"], r["msg_id"]) in by_key]
    else:
        open_batches = dict.fromkeys((r["num"], r["batch"]) for r in rows if needs_download(r) and not r["error"])
        open_batches = list(open_batches) or list(
            dict.fromkeys((r["num"], r["batch"]) for r in rows if needs_download(r))
        )
        picked = set(open_batches[: max(1, int(batches_per_run))])
        wanted = [r for r in rows if (r["num"], r["batch"]) in picked and needs_download(r)]
        wanted += [
            r
            for r in rows
            if not needs_download(r)  # attachment replaced on Telegram
            and r["media_id"] not in (None, media_id(by_key[(r["channel_id"], r["msg_id"])].msg))
        ]

    todo = []
    for r in wanted:
        it = by_key[(r["channel_id"], r["msg_id"])]
        folder = batch_root(cfg) / f"C{r['num']}_B{r['batch']:02d}"
        if cfg.folder_layout == "by_type":
            folder /= category_of(it.msg)
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{code_of(r)}_{r['name']}"
        if not force and target.exists() and target.stat().st_size == media_size(it.msg):
            db.reserve(r["channel_id"], it.msg, it.src, target)
            db.mark_done(r["channel_id"], it.msg.id, media_size(it.msg))
        else:
            it.target = db.reserve(r["channel_id"], it.msg, it.src, target)
            todo.append(it)
    with db.conn:  # recorded BEFORE downloading, so even a sudden reset cannot lose track
        db.conn.executemany(
            "UPDATE catalog SET delivered='pending' WHERE channel_id=? AND msg_id=?",
            [(it.src.cid, it.msg.id) for it in todo],
        )
    if not explicit:                      # the per-run budget does not cut a batch you asked for
        planned = len(todo)
        todo = trim_to_budget(todo, cfg.session_limit_bytes)
        if len(todo) < planned:
            say(f"⏸️ Per-run limit: {planned - len(todo)} file(s) wait for the next run "
                f"(session_limit_gb = {cfg.session_limit_bytes / 1_073_741_824:.1f}).")
    backup_history(db, cfg)
    say(f"⬇️ {len(todo)} file(s) to download ({human_size(sum(media_size(i.msg) for i in todo))}).")
    try:
        saved, errs, _ = await execute_downloads(todo, cfg, gate, db)
    finally:
        write_index(db, cfg)
    batch_report(db)
    print(
        f"\n{'⚠️' if errs else '✅'} Downloaded {len(saved)} of {len(todo)}."
        + (f" Failed (run again, or type the code in 'files'): {len(errs)}" if errs else "")
    )
    if not todo and not explicit:
        print("🎉 Every batch is downloaded.")
    return saved
