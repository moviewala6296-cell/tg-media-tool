"""The history database (SQLite). The same file and tables as v2.x — safe to reuse.

Identity of every record is (channel_id, msg_id). Every write is its own
committed transaction, so a Colab reset or a stop never loses track.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import time
from pathlib import Path

from .models import media_id, media_kind, media_size
from .util import say

_EXTRA_COLUMNS = {
    "media_id": "TEXT",
    "kind": "TEXT",
    "msg_date": "TEXT",
    "chat_title": "TEXT",
    "topic": "TEXT",
    "file_name": "TEXT",
}


class HistoryDB:
    """Everything the tool remembers: downloads, failures, texts, clones, codes, saved lists."""

    def __init__(self, path: Path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.conn = sqlite3.connect(str(path), timeout=30)
        self.conn.row_factory = sqlite3.Row
        # Rollback journal + FULL sync: safest choice, also on mounted folders (WAL is not).
        self.conn.execute("PRAGMA journal_mode=DELETE")
        self.conn.execute("PRAGMA synchronous=FULL")
        self._migrate()

    def _columns(self, table):
        return {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}

    def _migrate(self):
        old = self._columns("history")
        if old and "media_id" not in old:  # database made by the previous notebook
            backup = self.path.with_name(self.path.name + ".v1.bak")
            if not backup.exists():
                shutil.copy2(self.path, backup)
            say(f"🗄️ Upgrading your history database (copy kept: {backup.name})")
        with self.conn:
            self.conn.execute(
                """CREATE TABLE IF NOT EXISTS history(
                channel_id TEXT, msg_id INTEGER, file_path TEXT, size INTEGER,
                status TEXT, ts INTEGER, PRIMARY KEY (channel_id, msg_id))"""
            )
            have = self._columns("history")
            for col, kind in _EXTRA_COLUMNS.items():
                if col not in have:
                    self.conn.execute(f"ALTER TABLE history ADD COLUMN {col} {kind}")
            self.conn.execute(
                """CREATE TABLE IF NOT EXISTS failures(
                channel_id TEXT, msg_id INTEGER, error TEXT, ts INTEGER, PRIMARY KEY (channel_id, msg_id))"""
            )
            self.conn.execute(
                """CREATE TABLE IF NOT EXISTS texts(
                channel_id TEXT, msg_id INTEGER, chat_title TEXT, topic_id INTEGER, topic TEXT,
                date TEXT, edit_date TEXT, sender_id INTEGER, kind TEXT, text TEXT, text_markdown TEXT,
                entities TEXT, links TEXT, grouped_id TEXT, folder TEXT, PRIMARY KEY (channel_id, msg_id))"""
            )
            self.conn.execute(
                """CREATE TABLE IF NOT EXISTS clones(
                destination TEXT, channel_id TEXT, msg_id INTEGER, status TEXT, ts INTEGER,
                PRIMARY KEY (destination, channel_id, msg_id))"""
            )
            self.conn.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
            self.conn.execute(
                """CREATE TABLE IF NOT EXISTS sources(channel_id TEXT, topic_key INTEGER, num INTEGER,
                title TEXT, topic TEXT, PRIMARY KEY (channel_id, topic_key))"""
            )
            self.conn.execute(
                """CREATE TABLE IF NOT EXISTS catalog(channel_id TEXT, msg_id INTEGER, num INTEGER,
                seq INTEGER, batch INTEGER, name TEXT, size INTEGER, delivered TEXT,
                PRIMARY KEY (channel_id, msg_id))"""
            )
            self.conn.execute(
                """CREATE TABLE IF NOT EXISTS topicnums(channel_id TEXT, label TEXT, num INTEGER,
                PRIMARY KEY (channel_id, label))"""
            )
            self.conn.execute(
                """CREATE TABLE IF NOT EXISTS study(channel_id TEXT, msg_id INTEGER, delivered TEXT,
                PRIMARY KEY (channel_id, msg_id))"""
            )
            self.conn.execute(
                """CREATE TABLE IF NOT EXISTS scans(key TEXT PRIMARY KEY, last_id INTEGER,
                low_id INTEGER, complete INTEGER, scanned_at INTEGER)"""
            )
            self.conn.execute(
                """CREATE TABLE IF NOT EXISTS scan_msgs(key TEXT, msg_id INTEGER, data BLOB,
                title TEXT, folder TEXT, topic_id INTEGER, topic TEXT, PRIMARY KEY (key, msg_id))"""
            )
            self.conn.execute("CREATE INDEX IF NOT EXISTS history_path ON history(file_path)")

    # ----- meta -----
    def get_meta(self, key, default=None):
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set_meta(self, key, value):
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, str(value)))

    # ----- media downloads -----
    def get(self, cid, mid):
        return self.conn.execute("SELECT * FROM history WHERE channel_id=? AND msg_id=?", (cid, mid)).fetchone()

    def _claimed(self, path: Path, cid, mid) -> bool:
        return (
            self.conn.execute(
                "SELECT 1 FROM history WHERE file_path=? AND NOT (channel_id=? AND msg_id=?)",
                (str(path), cid, mid),
            ).fetchone()
            is not None
        )

    def reserve(self, cid, msg, src, desired: Path) -> Path:
        """Pick a file path no other message uses, and remember it so a restart can resume."""
        row, mid, fid = self.get(cid, msg.id), msg.id, media_id(msg)
        path = None
        if row and row["file_path"] and row["media_id"] in (None, fid):
            old = Path(row["file_path"])
            if old.parent == desired.parent and not self._claimed(old, cid, mid):
                path = old
        if path is None:
            path, n = desired, 1
            while self._claimed(path, cid, mid) or path.exists() or Path(f"{path}.part").exists():
                suffix = f"_{mid}" if n == 1 else f"_{mid}_{n}"
                path, n = desired.with_name(desired.stem + suffix + desired.suffix), n + 1
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO history(channel_id,msg_id,file_path,size,status,ts,media_id,kind,"
                "msg_date,chat_title,topic,file_name) VALUES(?,?,?,?,'pending',?,?,?,?,?,?,?)",
                (
                    cid,
                    mid,
                    str(path),
                    media_size(msg),
                    int(time.time()),
                    fid,
                    media_kind(msg),
                    msg.date.isoformat() if msg.date else None,
                    src.title,
                    src.topic,
                    msg.file.name,
                ),
            )
        return path

    def mark_done(self, cid, mid, size):
        with self.conn:
            self.conn.execute(
                "UPDATE history SET status='done', size=?, ts=? WHERE channel_id=? AND msg_id=?",
                (size, int(time.time()), cid, mid),
            )
            self.conn.execute("DELETE FROM failures WHERE channel_id=? AND msg_id=?", (cid, mid))

    def backfill_media_id(self, cid, mid, fid):
        with self.conn:
            self.conn.execute(
                "UPDATE history SET media_id=? WHERE channel_id=? AND msg_id=? AND media_id IS NULL", (fid, cid, mid)
            )

    def mark_failed(self, cid, mid, error):
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO failures VALUES(?,?,?,?)",
                (cid, mid, f"{type(error).__name__}: {error}"[:200], int(time.time())),
            )

    def failed_ids(self, cid):
        return {r[0] for r in self.conn.execute("SELECT msg_id FROM failures WHERE channel_id=?", (cid,))}

    def forget(self, cid, mids) -> int:
        n = 0
        with self.conn:
            for mid in mids:
                for table in ("history", "failures", "clones"):
                    cur = self.conn.execute(f"DELETE FROM {table} WHERE channel_id=? AND msg_id=?", (cid, mid))
                    n += cur.rowcount if table != "failures" else 0
        return n

    def ledger(self, cid):
        done, size = self.conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(size),0) FROM history WHERE channel_id=? AND status='done'", (cid,)
        ).fetchone()
        fails = self.conn.execute(
            "SELECT msg_id, error FROM failures WHERE channel_id=? ORDER BY ts DESC", (cid,)
        ).fetchall()
        return {"done_count": done, "done_bytes": size, "failed": len(fails), "recent_fails": fails[:5]}

    # ----- clone -----
    def clone_status(self, dest, cid, mid):
        row = self.conn.execute(
            "SELECT status FROM clones WHERE destination=? AND channel_id=? AND msg_id=?", (dest, cid, mid)
        ).fetchone()
        return row[0] if row else None

    def set_clone(self, dest, cid, mids, status):
        with self.conn:
            self.conn.executemany(
                "INSERT OR REPLACE INTO clones VALUES(?,?,?,?,?)",
                [(dest, cid, mid, status, int(time.time())) for mid in mids],
            )

    # ----- text -----
    def save_text(self, rec: dict) -> str:
        """Insert or update one text record; returns 'new', 'updated' or 'unchanged'."""
        old = self.conn.execute(
            "SELECT * FROM texts WHERE channel_id=? AND msg_id=?", (rec["channel_id"], rec["msg_id"])
        ).fetchone()
        if old and all(old[k] == v for k, v in rec.items()):
            return "unchanged"
        with self.conn:
            self.conn.execute(
                f"INSERT OR REPLACE INTO texts({','.join(rec)}) VALUES({','.join('?' * len(rec))})",
                tuple(rec.values()),
            )
        return "updated" if old else "new"

    # ----- Google Drive backup -----
    def merge_from(self, other: Path):
        """Add records from a backup without overwriting newer local ones."""
        self.conn.execute("ATTACH DATABASE ? AS bak", (str(other),))
        try:
            with self.conn:
                for table in (
                    "history",
                    "failures",
                    "texts",
                    "clones",
                    "meta",
                    "sources",
                    "catalog",
                    "topicnums",
                    "study",
                    "scans",
                    "scan_msgs",
                ):
                    theirs = {r[1] for r in self.conn.execute(f"PRAGMA bak.table_info({table})")}
                    cols = ",".join(c for c in self._columns(table) if c in theirs)
                    if not cols:
                        continue
                    verb = "REPLACE" if table == "history" else "IGNORE"
                    where = ""
                    if table == "history":  # a finished backup record beats a missing/unfinished local one
                        where = (
                            " WHERE status='done' AND NOT EXISTS(SELECT 1 FROM main.history h WHERE "
                            "h.channel_id=b.channel_id AND h.msg_id=b.msg_id AND h.status='done')"
                        )
                    self.conn.execute(
                        f"INSERT OR {verb} INTO main.{table}({cols}) SELECT {cols} FROM bak.{table} AS b{where}"
                    )
        finally:
            self.conn.execute("DETACH DATABASE bak")

    def backup_to(self, target: Path):
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.unlink(missing_ok=True)
        dst = sqlite3.connect(str(tmp))
        try:
            self.conn.backup(dst)
        finally:
            dst.close()
        if target.exists():  # keep one older generation in case the newest is damaged
            os.replace(target, target.with_name(target.name + ".prev"))
        os.replace(tmp, target)

    def close(self):
        self.conn.close()


def summary_line(db) -> str:
    """One line saying which database is open and what it holds (printed at the start of a run)."""
    done = db.conn.execute("SELECT COUNT(*) FROM history WHERE status='done'").fetchone()[0]
    lists = db.conn.execute("SELECT COUNT(*) FROM scans WHERE complete=1").fetchone()[0]
    return f"🗄️ History: {db.path} — {done} downloaded, {lists} saved channel list(s)"


def describe(db) -> list:
    """What this history database holds: counts, batches and the saved channel lists."""
    conn, lines = db.conn, [f"📄 History database: {db.path}"]
    try:
        check = conn.execute("PRAGMA quick_check").fetchone()[0]
        lines.append(f"   {db.path.stat().st_size / 1_048_576:.1f} MB · integrity: {check}")
    except (OSError, sqlite3.Error):
        pass
    done, done_bytes = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(size),0) FROM history WHERE status='done'"
    ).fetchone()
    lines.append(f"   downloads done : {done} ({done_bytes / 1_073_741_824:.2f} GB)")
    lines.append(f"   failures       : {conn.execute('SELECT COUNT(*) FROM failures').fetchone()[0]}")
    try:
        files, groups = conn.execute("SELECT COUNT(*), COUNT(DISTINCT num||'-'||batch) FROM catalog").fetchone()
        lines.append(f"   catalogued     : {files} file(s) in {groups} batch(es)")
    except sqlite3.Error:
        pass
    lines.append(f"   texts saved    : {conn.execute('SELECT COUNT(*) FROM texts').fetchone()[0]}")
    rows = conn.execute(
        "SELECT key, last_id, low_id, complete, scanned_at FROM scans ORDER BY scanned_at DESC"
    ).fetchall()
    lines.append(f"   saved channel lists: {len(rows)}")
    for r in rows[:20]:
        when = time.strftime("%d %b %Y %H:%M", time.localtime(r["scanned_at"] or 0))
        mark = "✅ complete  " if r["complete"] else "⬜ incomplete"
        lines.append(f"      {mark} {r['key']}  (newest #{r['last_id']}, read {when})")
    if not rows:
        lines.append("      (none — the next scan reads the channel once and saves the list)")
    return lines


def database_ok(path: Path) -> bool:
    """True when the SQLite file opens and passes a quick check."""
    try:
        con = sqlite3.connect(str(path))
        try:
            return con.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        finally:
            con.close()
    except sqlite3.DatabaseError:
        return False


def open_history(cfg) -> HistoryDB:
    """Open the history. A damaged file is set aside and rebuilt from the Drive backup."""
    if cfg.drive_dir and not Path("/content/drive/MyDrive").exists():
        try:
            from google.colab import drive
        except ImportError:
            raise ValueError("⚙️ use_google_drive only works inside Google Colab.") from None
        drive.mount("/content/drive")
    if cfg.history_db.exists() and not database_ok(cfg.history_db):
        aside = cfg.history_db.with_name(f"{cfg.history_db.name}.corrupt-{int(time.time())}")
        os.replace(cfg.history_db, aside)
        say(f"🩹 History file was damaged. It is kept as {aside.name}; restoring from backup.")
    db = HistoryDB(cfg.history_db)
    if cfg.drive_dir:
        newest = cfg.drive_dir / "history_backup.sqlite"
        for saved in (newest, newest.with_name(newest.name + ".prev")):
            if not saved.exists():
                continue
            if database_ok(saved):
                db.merge_from(saved)
                say(f"☁️ History merged from Drive ({saved.name}).")
                break
            os.replace(saved, saved.with_name(f"{saved.name}.corrupt-{int(time.time())}"))
            say(f"🩹 Drive backup {saved.name} is damaged; trying an older copy.")
    return db


def backup_history(db, cfg):
    """Copy the history to the Drive folder (when one is set)."""
    if not cfg.drive_dir:
        return
    try:
        db.backup_to(cfg.drive_dir / "history_backup.sqlite")
    except (OSError, sqlite3.Error) as exc:
        say(f"⚠️ Drive backup FAILED: {exc}. Local history is still safe.")
