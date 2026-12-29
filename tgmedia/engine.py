"""The download engine: chunked, resumable, parallel, with a shared flood gate.

This is the part that changes least often — keep it free of UI code.  Progress
is reported through ``progress.current`` (see progress.py).
"""
from __future__ import annotations

import asyncio
import errno
import json
import math
import os
import shutil
import time
from collections import Counter, deque
from dataclasses import dataclass
from pathlib import Path

from telethon import errors, utils
from telethon.tl import types
from telethon.tl.functions.upload import GetFileRequest

from . import progress as progress_mod
from . import runtime
from .logs import debug as log_debug
from .flood import FLOOD_ERRORS, TRANSIENT_ERRORS, ShortChunk, StopSession, handle_flood, tg_call
from .history import backup_history
from .models import category_of, format_clean_filename, media_id, media_kind, media_size, message_text
from .progress import BoardState, FileProgress
from .scanner import collect, fresh_messages, output_folder, print_skips
from .util import NOTICES, human_size, human_time, say, write_atomic

STALL_SECONDS = 90


# ---------------- 📈 SPEED & BOARD ----------------
class Speed:
    """Rolling transfer speed and per-file progress."""

    def __init__(self, window=8.0):
        self.window, self.samples, self.files = window, deque(), {}

    def record(self, key, done, total, name=""):
        st = self.files.setdefault(key, {"d": None, "t": total, "name": name, "s": deque(), "at": time.monotonic()})
        if st["d"] is None or done > st["d"]:
            st["at"] = time.monotonic()
        if st["d"] is not None and done > st["d"]:
            st["s"].append((time.monotonic(), done - st["d"]))
        if st["d"] is not None and done > st["d"]:  # first call may be resumed bytes: not "speed"
            self.samples.append((time.monotonic(), done - st["d"]))
        st["d"], st["t"] = done, total or st["t"]

    def file_rate(self, st) -> float:
        now = time.monotonic()
        while st["s"] and st["s"][0][0] < now - self.window:
            st["s"].popleft()
        return sum(b for _, b in st["s"]) / max(now - st["s"][0][0], 1.0) / 1_048_576 if st["s"] else 0.0

    def mib_per_sec(self):
        now = time.monotonic()
        while self.samples and self.samples[0][0] < now - self.window:
            self.samples.popleft()
        if not self.samples:
            return 0.0
        return sum(b for _, b in self.samples) / max(now - self.samples[0][0], 0.5) / 1_048_576


def board_state(head, sp: Speed, gate, got=0, total=0, chunk_mb=0.5) -> BoardState:
    """Work out everything the progress board shows (one place, all UIs read it)."""
    speed, wait = sp.mib_per_sec(), gate.remaining()
    eta = human_time((total - got) / (speed * 1_048_576)) if speed > 0.05 and total > got else "—"
    files = [
        FileProgress(
            name=st["name"][:60],
            done=st["d"] or 0,
            total=st["t"] or 0,
            rate_mbps=sp.file_rate(st),
            idle_sec=time.monotonic() - st["at"],
            paused=bool(wait),
        )
        for st in list(sp.files.values())[:8]
    ]
    return BoardState(
        head=head,
        files=files,
        speed_mbps=speed,
        eta=eta,
        pause_sec=wait,
        pace_mbps=chunk_mb / gate.gap if gate.gap else 0.0,
        got=got,
        total=total,
        notices=list(NOTICES),
    )


def show_board(head, sp, gate, got=0, total=0, chunk_mb=0.5):
    """Send the current numbers to whichever UI is plugged in."""
    progress_mod.current.board(board_state(head, sp, gate, got, total, chunk_mb))


# ---------------- 🌍 DATA-CENTRE POOL ----------------
class DcPool:
    """Connections to other Telegram data centres, borrowed once and returned at the end."""

    def __init__(self):
        self._lock, self._senders = asyncio.Lock(), {}

    async def sender(self, dc):
        client = runtime.require_client()
        async with self._lock:
            if dc not in self._senders:
                self._senders[dc] = await client._borrow_exported_sender(dc)
            return self._senders[dc]

    async def drop(self, dc):
        client = runtime.require_client()
        async with self._lock:
            sender = self._senders.pop(dc, None)
        if sender:
            try:
                await client._return_exported_sender(sender)
            except (ConnectionError, ValueError, errors.RPCError) as exc:
                say(f"⚠️ Could not release a connection: {exc}")

    async def close(self):
        for dc in list(self._senders):
            await self.drop(dc)


class NeedFallback(Exception):
    """Chunked mode cannot handle this file."""


def build_file_location(msg):
    """(file location, dc_id) for one message's attachment."""
    if msg.photo:
        p = msg.photo
        sizes = [s for s in p.sizes if hasattr(s, "w")]
        big = max(sizes, key=lambda s: utils._photo_size_byte_count(s) or 0) if sizes else None
        loc = types.InputPhotoFileLocation(
            id=p.id, access_hash=p.access_hash, file_reference=p.file_reference, thumb_size=big.type if big else "w"
        )
        return loc, p.dc_id
    d = msg.document
    loc = types.InputDocumentFileLocation(
        id=d.id, access_hash=d.access_hash, file_reference=d.file_reference, thumb_size=""
    )
    return loc, d.dc_id


def cleanup_part(part: Path):
    """Remove the .part file and its resume data."""
    for p in (part, Path(f"{part}.meta"), Path(f"{part}.meta.tmp")):
        p.unlink(missing_ok=True)


async def _telethon_download(msg, part: Path, cfg, gate, progress):
    """Fallback: Telethon's own downloader, cancelled only if it stops making progress."""
    client = runtime.require_client()
    last = [time.monotonic()]

    async def once():
        with open(part, "wb") as fh:

            def step(done, total):
                last[0] = time.monotonic()
                progress(done, total)

            task = asyncio.ensure_future(client.download_media(msg, file=fh, progress_callback=step))
            try:
                while not task.done():
                    await asyncio.wait({task}, timeout=1)
                    if not task.done() and time.monotonic() - last[0] > cfg.request_timeout * 4:
                        raise TimeoutError("download stalled")
                return task.result()
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    last[0] = time.monotonic()
    await tg_call(gate, cfg, once, f"download #{msg.id}")


async def fast_download(msg, part: Path, cfg, gate, pool: DcPool, progress):
    """Chunked, resumable download into `part`. Keeps finished chunks if anything goes wrong."""
    client = runtime.require_client()
    total = media_size(msg)
    part.parent.mkdir(parents=True, exist_ok=True)
    if total <= 0:
        return await _telethon_download(msg, part, cfg, gate, progress)

    location, dc = build_file_location(msg)
    cs, count = cfg.chunk_size, math.ceil(total / cfg.chunk_size)
    meta = Path(f"{part}.meta")
    signature = f"{location.id}:{total}:{cs}"
    done = set()
    if meta.exists() and part.exists() and part.stat().st_size == total:
        try:
            saved = json.loads(meta.read_text(encoding="utf-8"))
            if saved.get("sig") == signature:
                done = {i for i in saved.get("done", []) if isinstance(i, int) and 0 <= i < count}
        except (OSError, ValueError, AttributeError):
            say(f"⚠️ Resume data of #{msg.id} is damaged; restarting that file.")

    size_of = lambda i: min(cs, total - i * cs)  # noqa: E731
    have = [sum(map(size_of, done))]
    progress(have[0], total)
    fh = open(part, "r+b" if part.exists() else "w+b")
    active_dc, unsaved = [dc or client.session.dc_id], [0]

    def checkpoint():
        fh.flush()
        os.fsync(fh.fileno())  # data must be on disk before we claim it is
        write_atomic(meta, json.dumps({"sig": signature, "done": sorted(done)}))
        unsaved[0] = 0

    async def fetch(index):
        attempt = 0
        while True:
            await gate.wait(paced=False)
            target = active_dc[0]
            try:
                # limit must always be the full chunk size, also for the last (shorter) chunk
                request = GetFileRequest(location=location, offset=index * cs, limit=cs)
                if target == client.session.dc_id:
                    result = await asyncio.wait_for(client(request), cfg.request_timeout)
                else:
                    sender = await pool.sender(target)
                    result = await asyncio.wait_for(sender.send(request), cfg.request_timeout)
                if not hasattr(result, "bytes"):
                    raise NeedFallback("file is served by a CDN")
                if len(result.bytes) != size_of(index):
                    raise ShortChunk(f"got {len(result.bytes)} of {size_of(index)} bytes")
                gate.note(len(result.bytes))     # to measure the rate Telegram allows
                return result.bytes
            except errors.FileMigrateError as exc:
                active_dc[0] = exc.new_dc
                attempt += 1
                if attempt > cfg.max_retries:
                    raise
            except FLOOD_ERRORS as exc:
                handle_flood(
                    gate,
                    exc,
                    f"download #{msg.id}"
                    + (", non-Premium speed limit" if isinstance(exc, errors.FloodPremiumWaitError) else ""),
                )
            except errors.LimitInvalidError:
                raise NeedFallback("chunk size refused")
            except TRANSIENT_ERRORS:
                attempt += 1
                if attempt > cfg.max_retries:
                    raise
                if target != client.session.dc_id:
                    await pool.drop(target)
                await asyncio.sleep(min(2**attempt, 20))

    queue = deque(i for i in range(count) if i not in done)

    async def worker():
        while queue:
            index = queue.popleft()
            data = await fetch(index)
            fh.seek(index * cs)
            fh.write(data)
            done.add(index)
            have[0] += len(data)
            unsaved[0] += 1
            if unsaved[0] >= 32:  # flushing to disk too often slows downloads
                checkpoint()
            progress(have[0], total)

    fallback = False
    try:
        fh.truncate(total)
        workers = [asyncio.ensure_future(worker()) for _ in range(min(cfg.chunk_workers, len(queue)))]
        try:
            await asyncio.gather(*workers)
        finally:  # stop the others before the file is closed
            for w in workers:
                w.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
    except NeedFallback as exc:
        say(f"ℹ️ #{msg.id}: {exc}; using the standard downloader.")
        fallback = True
    finally:
        try:
            checkpoint()  # also runs on Stop / errors, so resume keeps everything
        finally:
            fh.close()
    if fallback:
        cleanup_part(part)
        await _telethon_download(msg, part, cfg, gate, progress)
    elif len(done) != count:
        raise IOError(f"incomplete: {len(done)}/{count} chunks")


async def download_to(msg, entity, target: Path, cfg, gate, pool, progress) -> int:
    """Download one message's file to `target`; the final name appears only after verification."""
    client = runtime.require_client()
    part = Path(f"{target}.part")
    for refresh in range(3):
        try:
            await fast_download(msg, part, cfg, gate, pool, progress)
            break
        except (errors.FileReferenceExpiredError, errors.FileReferenceInvalidError):
            if refresh == 2:
                raise
            old = media_id(msg)
            msg = await tg_call(
                gate, cfg, lambda: client.get_messages(entity, ids=msg.id), "refreshing file link",
                timeout=cfg.lookup_timeout,
            )
            if not msg or not media_kind(msg) or media_id(msg) != old:
                raise ValueError("the attachment was deleted or replaced; run again")
    size, expected = part.stat().st_size, media_size(msg)
    if size == 0 or (expected and size != expected):
        cleanup_part(part)
        raise IOError(f"size check failed: {size} bytes, expected {expected}")
    os.replace(part, target)
    cleanup_part(part)
    return size


def trim_to_budget(items, limit_bytes: int):
    """Keep items until the per-run byte budget is used up (0 = no limit)."""
    if not limit_bytes:
        return items
    kept, used = [], 0
    for it in items:
        size = media_size(it.msg)
        if kept and used + size > limit_bytes:
            break
        kept.append(it)
        used += size
    return kept


def disk_allows(target: Path, size: int, reserved: int) -> bool:
    """True when the disk has room for this file on top of what is already promised."""
    part = Path(f"{target}.part")
    used = getattr(part.stat(), "st_blocks", 0) * 512 if part.exists() else 0
    return shutil.disk_usage(target.parent).free > size - used + reserved + 200 * 1_048_576


# ---------------- ⬇️ PLANNING ----------------
def plan_downloads(items, cfg, db, stats):
    """Decide what to download now; each decision is also the status shown in the ledger."""
    todo, rows, new_per_chat = [], {}, Counter()
    budget = cfg.session_limit_bytes or None  # None = unlimited
    for it in items:
        if not it.kind:
            continue
        msg, cid, size = it.msg, it.src.cid, media_size(it.msg)
        row, forced = db.get(cid, msg.id), msg.id in cfg.redownload_ids
        same = bool(row) and row["media_id"] in (None, media_id(msg))
        path = Path(row["file_path"]) if row and row["file_path"] else None
        status = None
        if same and row["status"] == "done" and not forced:
            db.backfill_media_id(cid, msg.id, media_id(msg))
            if not (cfg.redownload_missing and not (path and path.exists())):
                status = "DONE"
        elif (
            same
            and row["status"] == "pending"
            and not forced
            and path
            and path.exists()
            and path.stat().st_size == size
        ):
            db.mark_done(cid, msg.id, size)  # stopped just after the file was finished
            status = "DONE"
        if status:
            stats["already_done"] += 1
        elif not forced and new_per_chat[cid] >= cfg.max_media_per_chat:
            status = "SKIP-LIMIT"
            stats["postponed_count"] += 1
        elif budget is not None and size > budget:
            status = "SKIP-BUDGET"
            stats["postponed_budget"] += 1
            if size > cfg.session_limit_bytes:
                say(f"⚠️ #{msg.id} ({human_size(size)}) is bigger than the whole session limit; raise it.")
        else:
            status = "RETRY" if msg.id in db.failed_ids(cid) else "PENDING"
            budget = None if budget is None else budget - size
            new_per_chat[cid] += 1
            folder = output_folder(it.src, cfg)
            if cfg.folder_layout == "by_type":
                folder = folder / category_of(msg)
            folder.mkdir(parents=True, exist_ok=True)
            it.target = db.reserve(cid, msg, it.src, folder / format_clean_filename(msg, cfg))
            todo.append(it)
        rows.setdefault(cid, []).append(
            f"   [{status:<11}] #{msg.id:<7} {human_size(size):>10}  {format_clean_filename(msg, cfg)}"
        )
    return todo, rows


def print_ledger(db, rows):
    """One summary line per chat; the per-file detail goes to the debug log."""
    for cid, lines in rows.items():
        led = db.ledger(cid)
        counts = Counter(line.split("]")[0].strip("   [") for line in lines)
        parts = ", ".join(f"{v} × {k}" for k, v in sorted(counts.items()))
        print(f"📒 {cid}: {led['done_count']} done before ({human_size(led['done_bytes'])}), "
              f"{led['failed']} failed · this run: {parts}")
        for mid, err in led["recent_fails"]:
            print(f"   ❌ #{mid}: {err}")
        for line in lines:
            log_debug("ledger %s", line)


# ---------------- ⬇️ RUNNING ----------------
class Stalled(Exception):
    """A download stopped receiving data."""


async def execute_downloads(todo, cfg, gate, db):
    """Download the planned items in parallel. Returns (saved paths, failed message IDs, counters)."""
    await fresh_messages(todo, cfg, gate)
    gate.limit_mb, gate.chunk_mb = cfg.max_speed_mb, cfg.chunk_size / 1_048_576
    if gate.speed_cap:
        say(f"🚦 Downloading at up to {gate.speed_cap:.1f} MB/s (your max_speed_mb setting).")
    sp, pool, queue = Speed(), DcPool(), deque(todo)
    saved, errs, result, reserved = [], [], Counter(), {}
    last_backup, stalls = [0.0], Counter()
    total = sum(media_size(i.msg) for i in todo)
    chunk_mb = cfg.chunk_size / 1_048_576

    async def watched(job, key):
        """Wait for one download; cancel it if no data arrives (the partial file is kept)."""
        try:
            while not job.done():
                await asyncio.wait({job}, timeout=min(5, STALL_SECONDS))
                st = sp.files.get(key)
                if st and gate.remaining():
                    st["at"] = time.monotonic()  # a Telegram pause is not a stall
                elif st and not job.done() and time.monotonic() - st["at"] > STALL_SECONDS:
                    raise Stalled(f"no data for {STALL_SECONDS}s")
            return job.result()
        finally:
            if not job.done():
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)

    async def worker():
        while queue:
            it = queue.popleft()
            key, size = (it.src.cid, it.msg.id), media_size(it.msg)
            try:
                if not disk_allows(it.target, size, sum(reserved.values())):
                    result["disk"] += 1
                    say(f"💽 Not enough free disk for #{it.msg.id} ({human_size(size)}); postponed.")
                    continue
                reserved[key] = size
                sp.record(key, 0, size, it.target.name)
                sp.files[key]["d"] = None  # resumed bytes are not "speed"
                got = await watched(
                    runtime.spawn(
                        download_to(
                            it.msg, it.src.entity, it.target, cfg, gate, pool,
                            lambda d, t: sp.record(key, d, t, it.target.name),
                        )
                    ),
                    key,
                )
                db.mark_done(*key, got)
                saved.append(str(it.target))
                result["files"] += 1
                result["bytes"] += got
                if time.monotonic() - last_backup[0] > 20:  # also saved when the run ends
                    last_backup[0] = time.monotonic()
                    backup_history(db, cfg)
            except Stalled as exc:
                stalls[key] += 1
                if stalls[key] <= 2:
                    queue.append(it)
                    say(f"💤 #{it.msg.id} stopped receiving data; it will be retried after the others.")
                else:
                    db.mark_failed(*key, exc)
                    errs.append(it.msg.id)
            except OSError as exc:
                if exc.errno == errno.ENOSPC:
                    raise StopSession("💽 The disk is full. Free some space and run again.")
                db.mark_failed(*key, exc)
                errs.append(it.msg.id)
                say(f"❌ #{it.msg.id}: {type(exc).__name__}: {exc}")
            except errors.UnauthorizedError:
                raise StopSession("🔐 Telegram logged this session out. Run the login step again.")
            except Exception as exc:  # one bad file must not stop the rest; it is recorded and shown
                db.mark_failed(*key, exc)
                errs.append(it.msg.id)
                say(f"❌ #{it.msg.id}: {type(exc).__name__}: {exc}")
            finally:
                reserved.pop(key, None)
                sp.files.pop(key, None)

    async def monitor():
        while True:
            active = sum(st["d"] or 0 for st in sp.files.values())
            show_board(f"⬇️ {result['files']} of {len(todo)} files done", sp, gate, result["bytes"] + active, total, chunk_mb)
            await asyncio.sleep(1.0)

    if todo:
        tasks = [runtime.spawn(worker()) for _ in range(cfg.parallel_downloads)]
        ui = runtime.spawn(monitor())
        try:
            await asyncio.gather(*tasks)
        finally:
            for t in tasks + [ui]:
                t.cancel()
            await asyncio.gather(*tasks, ui, return_exceptions=True)
            await pool.close()
            show_board(f"🏁 {result['files']} of {len(todo)} files done", sp, gate, result["bytes"], total, chunk_mb)
    return saved, errs, result


async def run_download(cfg, gate, db, forget_all: bool = False):
    """The plain download mode (no batches): scan, plan, download, summarise."""
    items, stats, folders = await collect(cfg, gate, db)
    if forget_all:
        n = sum(db.forget(it.src.cid, [it.msg.id]) for it in items if it.kind)
        say(f"♻️ Redownload: forgot {n} history record(s) — every file is fetched again.")
    if cfg.remove_history_ids:
        n = sum(db.forget(cid, cfg.remove_history_ids) for cid in {i.src.cid for i in items})
        say(f"🧹 Forgot {n} history record(s): {sorted(cfg.remove_history_ids)}. Now clear that setting.")
    todo, rows = plan_downloads(items, cfg, db, stats)
    todo = trim_to_budget(todo, cfg.session_limit_bytes)
    if cfg.show_ledger:
        print_ledger(db, rows)

    saved, errs, result = await execute_downloads(todo, cfg, gate, db)

    print(f"\n{'⚠️' if errs or stats['links_failed'] else '✅'} SESSION SUMMARY")
    print(f"   Messages scanned: {stats['scanned']} | links OK: {stats['links_ok']}, failed: {stats['links_failed']}")
    if cfg.text or cfg.captions:
        for label in ("text", "caption"):
            print(
                f"   📝 {label}s: {stats[label + '_new']} new, {stats[label + '_updated']} updated, "
                f"{stats[label + '_unchanged']} already saved"
            )
        print(f"   📄 text files written: {stats['text_files']}")
    if cfg.kinds:
        print(
            f"   ⬇️ downloaded: {result['files']} ({human_size(result['bytes'])}) | already done: "
            f"{stats['already_done']} | failed: {len(errs)}"
        )
        later = stats["postponed_budget"] + stats["postponed_count"] + result["disk"]
        if later:
            print(
                f"   ⏸️ still pending: {later} (budget {stats['postponed_budget']}, per-chat limit "
                f"{stats['postponed_count']}, disk {result['disk']}) — run again later"
            )
    print_skips(stats)
    if errs:
        print(f"   Failed message IDs (retried next run): {errs[:30]}")
    for folder in sorted({str(Path(p).parent) for p in saved} | folders)[:10]:
        print(f"   📁 {folder}")
    return saved
