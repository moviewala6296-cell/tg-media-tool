"""The download engine against a fake Telegram: chunked, resumed, limited, no sticky cap."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from conftest import fake_message

from tgmedia import engine, runtime
from tgmedia.flood import FloodGate
from tgmedia.history import HistoryDB
from tgmedia.models import Item, Source
from tgmedia.settings import build_config, defaults

MB = 1024 * 1024


def cfg_for(tmp_path, **over):
    values = defaults()
    values.update(
        links_input="https://t.me/c/1234567890/45",
        data_dir=str(tmp_path),
        history_db_path=str(tmp_path / "history.sqlite"),
        folder_template=str(tmp_path / "downloads" / "{username}_{channel_id}"),
        chunk_size_kb=1024,
        use_google_drive=False,
    )
    values.update(over)
    return build_config(values)


def test_chunked_download_writes_exact_bytes(tmp_path, fake_client):
    data = bytes(range(256)) * (2 * MB // 256) + b"tail"  # 2 MB + 4 bytes → 3 chunks
    client = fake_client(data)
    cfg = cfg_for(tmp_path)
    gate = FloodGate(cfg.pacing_sec, cfg.max_flood_wait)
    msg = fake_message(len(data))
    part = tmp_path / "f.mp4.part"
    seen = []
    asyncio.run(engine.fast_download(msg, part, cfg, gate, None, lambda d, t: seen.append((d, t))))
    assert part.read_bytes() == data
    assert client.calls == 3, "one request per chunk"
    assert seen[-1] == (len(data), len(data))
    assert Path(f"{part}.meta").exists(), "resume data is kept until the file is finished"


def test_resume_skips_finished_chunks(tmp_path, fake_client):
    data = b"x" * (2 * MB)
    client = fake_client(data)
    cfg = cfg_for(tmp_path)
    gate = FloodGate(cfg.pacing_sec, cfg.max_flood_wait)
    msg = fake_message(len(data))
    part = tmp_path / "f.mp4.part"
    part.write_bytes(data[:MB] + b"\0" * (len(data) - MB))  # a previous run got the first chunk
    from tgmedia.engine import build_file_location

    location, _dc = build_file_location(msg)
    sig = f"{location.id}:{len(data)}:{cfg.chunk_size}"
    Path(f"{part}.meta").write_text(json.dumps({"sig": sig, "done": [0]}), encoding="utf-8")
    asyncio.run(engine.fast_download(msg, part, cfg, gate, None, lambda d, t: None))
    assert part.read_bytes() == data
    assert client.calls == 1, "the finished chunk is not asked for again"


def test_download_to_renames_and_verifies(tmp_path, fake_client):
    data = b"abc" * 400_000
    fake_client(data)
    cfg = cfg_for(tmp_path)
    gate = FloodGate(cfg.pacing_sec, cfg.max_flood_wait)
    msg = fake_message(len(data))
    target = tmp_path / "lecture.mp4"
    size = asyncio.run(engine.download_to(msg, None, target, cfg, gate, None, lambda d, t: None))
    assert size == len(data) and target.read_bytes() == data
    assert not Path(f"{target}.part").exists() and not Path(f"{target}.part.meta").exists()


def test_execute_downloads_end_to_end(tmp_path, fake_client):
    data = b"z" * (1 * MB + 77)
    fake_client(data)
    cfg = cfg_for(tmp_path)
    db = HistoryDB(tmp_path / "history.sqlite")
    gate = FloodGate(cfg.pacing_sec, cfg.max_flood_wait, db)
    msg = fake_message(len(data), msg_id=99)
    src = Source("-1001234567890", None, "Study", "study", None, None)
    target = tmp_path / "out" / "lecture.mp4"
    target.parent.mkdir(parents=True, exist_ok=True)
    item = Item(msg, src, "document", target=db.reserve(src.cid, msg, src, target))
    saved, errs, result = asyncio.run(engine.execute_downloads([item], cfg, gate, db))
    assert not errs and result["files"] == 1
    assert Path(saved[0]).read_bytes() == data
    row = db.get(src.cid, 99)
    assert row["status"] == "done" and row["size"] == len(data)
    db.close()


def test_second_run_does_not_download_again(tmp_path, fake_client):
    data = b"q" * 5000
    client = fake_client(data)
    cfg = cfg_for(tmp_path)
    db = HistoryDB(tmp_path / "history.sqlite")
    msg = fake_message(len(data), msg_id=5)
    src = Source("-1001234567890", None, "Study", "study", None, None)
    target = tmp_path / "out" / "a.mp4"
    target.parent.mkdir(parents=True, exist_ok=True)
    item = Item(msg, src, "document", target=db.reserve(src.cid, msg, src, target))
    asyncio.run(engine.execute_downloads([item], cfg, FloodGate(0, 60, db), db))
    first_calls = client.calls
    from collections import Counter

    todo, _rows = engine.plan_downloads([item], cfg, db, Counter())
    assert todo == [], "a finished file is not planned again"
    assert client.calls == first_calls
    db.close()


def test_speed_ceiling_is_per_run_only(tmp_path):
    """A Telegram pause slows this run a little; the next run starts at full speed."""
    db = HistoryDB(tmp_path / "history.sqlite")
    db.set_meta("safe_mb", 1)  # written by the old v2 version
    gate = FloodGate(0.095, 60, db)
    assert gate.speed_cap == 0.0, "a remembered safe speed must not throttle a run"
    assert gate.gap == 0.0

    gate.trip(30, "download #1")
    assert gate.remaining() > 0, "the cooldown itself is respected"
    assert 1.0 <= gate.speed_cap <= 8.0, "this run slows down a little after a pause"
    assert db.get_meta("safe_mb") == "1", "nothing is written to the database"

    fresh = FloodGate(0.095, 60, db)
    assert fresh.speed_cap == 0.0, "a new run starts at full speed again"


def test_user_speed_limit_still_works():
    gate = FloodGate(0.095, 60)
    gate.limit_mb, gate.chunk_mb = 2.0, 1.0
    assert gate.speed_cap == 2.0
    assert gate.gap == 0.5, "one 1 MB chunk every 0.5 s = 2 MB/s"
    gate.limit_mb = 0.0
    assert gate.gap == 0.0


def test_chunk_size_default_is_one_mb(tmp_path):
    cfg = cfg_for(tmp_path)
    assert cfg.chunk_size == MB and cfg.chunk_workers == 6 and cfg.parallel_downloads == 4
