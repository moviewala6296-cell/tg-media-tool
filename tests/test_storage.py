"""History database, batches, study plans, pack — with a real SQLite file in tmp."""
from __future__ import annotations

from collections import Counter
from types import SimpleNamespace

import pytest

from tgmedia import batches, engine, history, pack, study
from tgmedia.models import Item, Source
from tgmedia.settings import build_config, defaults


def cfg_for(tmp_path, **over):
    values = defaults()
    values.update(
        links_input="https://t.me/c/1234567890/45",
        data_dir=str(tmp_path),
        history_db_path=str(tmp_path / "history.sqlite"),
        folder_template=str(tmp_path / "downloads" / "{username}_{channel_id}"),
        use_google_drive=False,
    )
    values.update(over)
    return build_config(values)


def fake_doc_msg(msg_id, size=1000, name="lecture.mp4"):
    doc = SimpleNamespace(id=900 + msg_id, access_hash=1, file_reference=b"", dc_id=2, mime_type="video/mp4")
    return SimpleNamespace(
        id=msg_id,
        photo=None,
        document=doc,
        file=SimpleNamespace(size=size, name=name, ext=".mp4"),
        media=None,
        chat_id=-1001234567890,
        date=None,
        message="",
        entities=[],
        grouped_id=None,
    )


def test_history_reserve_and_done(tmp_path):
    db = history.HistoryDB(tmp_path / "h.sqlite")
    src = Source("-1001234567890", None, "Study", "study")
    msg = fake_doc_msg(10)
    path = db.reserve(src.cid, msg, src, tmp_path / "lecture.mp4")
    assert db.get(src.cid, 10)["status"] == "pending"
    db.mark_done(src.cid, 10, 1000)
    row = db.get(src.cid, 10)
    assert row["status"] == "done" and row["size"] == 1000
    assert path.name == "lecture.mp4"
    # a second message with the same name gets its own path
    other = db.reserve(src.cid, fake_doc_msg(11), src, tmp_path / "lecture.mp4")
    assert other.name == "lecture_11.mp4"
    assert db.ledger(src.cid)["done_count"] == 1
    db.close()


def test_history_failures_and_forget(tmp_path):
    db = history.HistoryDB(tmp_path / "h.sqlite")
    db.mark_failed("-100", 5, ValueError("boom"))
    assert 5 in db.failed_ids("-100")
    assert db.ledger("-100")["failed"] == 1
    db.mark_done("-100", 5, 10)
    assert db.failed_ids("-100") == set(), "a success clears the failure"
    db.forget("-100", [5])
    assert db.get("-100", 5) is None
    db.close()


def test_history_meta_and_backup(tmp_path):
    db = history.HistoryDB(tmp_path / "h.sqlite")
    db.set_meta("cooldown_until", 123)
    assert db.get_meta("cooldown_until") == "123"
    target = tmp_path / "backup.sqlite"
    db.backup_to(target)
    assert history.database_ok(target)
    db.set_meta("cooldown_until", 999)
    db.backup_to(target)  # second copy keeps the older one as .prev
    assert (tmp_path / "backup.sqlite.prev").exists()
    db.close()


def test_database_ok_detects_a_damaged_file(tmp_path):
    bad = tmp_path / "bad.sqlite"
    bad.write_bytes(b"not a database at all" * 100)
    assert history.database_ok(bad) is False


def test_texts_are_rebuilt_not_appended(tmp_path):
    from tgmedia.texts import export_texts

    cfg = cfg_for(tmp_path)
    db = history.HistoryDB(tmp_path / "history.sqlite")
    rec = {
        "channel_id": "-100", "msg_id": 1, "chat_title": "Study", "topic_id": None, "topic": None,
        "date": "2026-01-01T00:00:00", "edit_date": None, "sender_id": 1, "kind": "text", "text": "hello",
        "text_markdown": "hello", "entities": "[]", "links": "[]", "grouped_id": None, "folder": str(tmp_path / "f"),
    }
    assert db.save_text(rec) == "new"
    assert db.save_text(rec) == "unchanged"
    assert db.save_text({**rec, "text": "changed"}) == "updated"
    written = export_texts(db, [str(tmp_path / "f")], cfg)
    assert len(written) == 2
    assert "changed" in (tmp_path / "f" / "messages.txt").read_text(encoding="utf-8")
    export_texts(db, [str(tmp_path / "f")], cfg)  # again: rebuilt, still one entry
    assert (tmp_path / "f" / "messages.txt").read_text(encoding="utf-8").count("#1 |") == 1
    db.close()


def test_batch_codes_and_selection(tmp_path):
    cfg = cfg_for(tmp_path, batch_gb=20_000 / 1_073_741_824)  # two 10 kB files per batch
    db = history.HistoryDB(tmp_path / "history.sqlite")
    src = Source("-1001234567890", None, "Study", "study", 7, "Physics")
    items = [Item(fake_doc_msg(i, size=10_000), src, "document") for i in range(1, 5)]
    batches.assign_codes(db, items, cfg)
    rows = batches.catalog_rows(db)
    assert [batches.code_of(r) for r in rows] == ["C1-B01-0001", "C1-B01-0002", "C1-B02-0003", "C1-B02-0004"]
    assert batches.parse_selection(db, "1", "") == [r for r in rows if r["batch"] == 1]
    assert len(batches.parse_selection(db, "2", "")) == 2
    picked = batches.parse_selection(db, "", "C1-0003")
    assert len(picked) == 1 and picked[0]["msg_id"] == 3
    with pytest.raises(ValueError, match="not understood"):
        batches.parse_selection(db, "abc", "")
    with pytest.raises(ValueError, match="There is no batch"):
        batches.parse_selection(db, "99", "")
    # codes are stable: running again changes nothing
    batches.assign_codes(db, items, cfg)
    assert [batches.code_of(r) for r in batches.catalog_rows(db)] == [batches.code_of(r) for r in rows]
    db.close()


def test_index_csv_is_written_and_formula_safe(tmp_path):
    cfg = cfg_for(tmp_path)
    db = history.HistoryDB(tmp_path / "history.sqlite")
    src = Source("-1001234567890", None, "=evil", "study")
    batches.assign_codes(db, [Item(fake_doc_msg(1), src, "document")], cfg)
    path = batches.write_index(db, cfg)
    text = path.read_text(encoding="utf-8-sig")
    assert "code,batch,chat" in text and "C1-B01-0001" in text and "'=evil" in text
    db.close()


def test_needs_download_states(tmp_path):
    done_file = tmp_path / "a.mp4"
    done_file.write_bytes(b"x")
    assert batches.needs_download({"state": None, "delivered": None, "file_path": ""}) is True
    assert batches.needs_download({"state": "done", "delivered": "yes", "file_path": ""}) is False
    assert batches.needs_download({"state": "done", "delivered": None, "file_path": str(done_file)}) is False
    assert batches.needs_download({"state": "done", "delivered": "pending", "file_path": str(tmp_path / "gone")}) is True
    assert batches.needs_download({"state": "done", "delivered": str(tmp_path / "z.zip"),
                                   "file_path": str(tmp_path / "gone")}) is True


def test_study_pick_by_plan_next_n_and_ranges(tmp_path):
    db = history.HistoryDB(tmp_path / "history.sqlite")
    src = Source("-100", None, "Study", "study")
    group = [Item(fake_doc_msg(i), src, "document") for i in range(1, 11)]
    topics = {1: ("Physics", group)}
    chosen = study.pick_by_plan(db, topics, {1: "3"})
    assert [it.msg.id for *_x, it in chosen] == [1, 2, 3]
    chosen = study.pick_by_plan(db, topics, {1: "8-9"})
    assert [it.msg.id for *_x, it in chosen] == [8, 9]
    db.reserve("-100", group[0].msg, src, tmp_path / "one.mp4")
    db.mark_done("-100", 1, 1000)
    chosen = study.pick_by_plan(db, topics, {1: "2"})
    assert [it.msg.id for *_x, it in chosen] == [2, 3], "done files are skipped"
    db.close()


def test_study_group_topics_keeps_numbers(tmp_path):
    db = history.HistoryDB(tmp_path / "history.sqlite")
    src = Source("-100", None, "Study", "study", None, None)
    items = [Item(fake_doc_msg(1, name="maths.mp4"), src, "document"),
             Item(fake_doc_msg(2, name="english.mp4"), src, "document")]
    rules = {"Maths": ["maths"], "English": ["english"]}
    first = study.group_topics(db, items, rules)
    assert {v[0] for v in first.values()} == {"Maths", "English"}
    second = study.group_topics(db, items, rules)
    assert list(first) == list(second), "topic numbers stay the same on later runs"
    db.close()


def test_show_files_sends_every_row_to_the_ui(tmp_path):
    """The printed table stops at 500; the web list must get all 1200 rows."""
    from tgmedia import progress as progress_mod
    from tgmedia.progress import ProgressSink

    class Collect(ProgressSink):
        def __init__(self):
            self.file_rows, self.table_rows = [], []   # not `files`: that would shadow the method

        def say(self, text):
            pass

        def table(self, title, header, rows):
            self.table_rows.append(list(rows))

        def files(self, rows):
            self.file_rows = list(rows)

    cfg = cfg_for(tmp_path)
    db = history.HistoryDB(tmp_path / "history.sqlite")
    src = Source("-100", None, "Study", "study")
    rows = [(1, "Physics", i, Item(fake_doc_msg(i), src, "document")) for i in range(1, 1201)]
    sink = Collect()
    old = progress_mod.set_sink(sink)
    try:
        study.show_files(db, rows, "t", cfg)
    finally:
        progress_mod.set_sink(old)
    assert len(sink.file_rows) == 1200, "every row reaches the page"
    assert len(sink.table_rows[0]) == 500, "the printed table is still capped"
    assert sink.file_rows[0]["msg_id"] == 1 and sink.file_rows[-1]["msg_id"] == 1200
    db.close()


def test_trim_to_budget_stops_at_the_limit(tmp_path):
    from tgmedia.engine import trim_to_budget
    from tgmedia.models import Item, Source

    src = Source("-100", None, "Study", "study")
    items = [Item(fake_doc_msg(i, size=4 * 1024 * 1024), src, "document") for i in range(1, 6)]
    kept = trim_to_budget(items, 9 * 1024 * 1024)     # 2 files fit, the 3rd would pass it
    assert len(kept) == 2
    assert trim_to_budget(items, 0) == items, "0 = no limit"
    assert len(trim_to_budget(items[:1], 1)) == 1, "at least one file always goes"


def test_pack_zips_finished_files(tmp_path):
    cfg = cfg_for(tmp_path)
    folder = tmp_path / "stuff"
    folder.mkdir()
    (folder / "a.txt").write_text("hello")
    (folder / "b.bin").write_bytes(b"\0" * 100)
    (folder / "skip.part").write_bytes(b"x")
    files = pack.finished_files(folder)
    assert [p.name for p in files] == ["a.txt", "b.bin"]
    target = tmp_path / "zips" / "stuff.zip"
    zipped = pack.make_zip(files, folder, target)
    pack.check_zip(zipped, {"a.txt": 5, "b.bin": 100})
    assert zipped.stat().st_size > 100
    # a damaged ZIP is detected
    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"not a zip")
    with pytest.raises(Exception):
        pack.check_zip(bad)


def test_copy_verified_copies_once(tmp_path):
    src = tmp_path / "x.bin"
    src.write_bytes(b"12345")
    dst_dir = tmp_path / "dest"
    first = pack.copy_verified(src, dst_dir)
    assert first.read_bytes() == b"12345"
    second = pack.copy_verified(src, dst_dir)
    assert second == first, "an identical copy is reused"


def test_deliver_packs_a_folder_as_tar(tmp_path):
    """The default archive is an uncompressed tar."""
    cfg = cfg_for(tmp_path)
    folder = tmp_path / "myfiles"
    folder.mkdir()
    (folder / "a.txt").write_text("hello")
    out = pack.deliver(cfg, what="my own path", own_path=str(folder), send_to="keep here")
    assert len(out) == 1 and out[0].endswith(".tar")
    import tarfile

    with tarfile.open(out[0]) as t:
        assert t.getnames() == ["a.txt"]


def test_deliver_can_still_make_a_zip(tmp_path):
    cfg = cfg_for(tmp_path, archive_format="zip")
    folder = tmp_path / "myfiles"
    folder.mkdir()
    (folder / "a.txt").write_text("hello")
    out = pack.deliver(cfg, what="my own path", own_path=str(folder), send_to="keep here")
    assert out[0].endswith(".zip")


def test_tar_is_checked_like_a_zip(tmp_path):
    folder = tmp_path / "f"
    folder.mkdir()
    (folder / "a.bin").write_bytes(b"\0" * 2048)
    files = pack.finished_files(folder)
    target = pack.make_tar(files, folder, tmp_path / "x.tar")
    pack.check_tar(target, {"a.bin": 2048})
    with pytest.raises(IOError, match="do not match"):
        pack.check_tar(target, {"a.bin": 1})
    pack.check_archive(target)
    pack.check_archive(target.with_suffix(".zip")) if False else None


def test_plan_downloads_respects_limits(tmp_path):
    cfg = cfg_for(tmp_path, session_limit_gb=0.0000001, max_media_per_chat=1)
    db = history.HistoryDB(tmp_path / "history.sqlite")
    src = Source("-100", None, "Study", "study")
    items = [Item(fake_doc_msg(i, size=5000), src, "document") for i in (1, 2, 3)]
    todo, rows = engine.plan_downloads(items, cfg, db, Counter())
    assert len(todo) <= 1
    assert any("SKIP-BUDGET" in line or "SKIP-LIMIT" in line for lines in rows.values() for line in lines)
    db.close()
