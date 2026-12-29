"""End-to-end: a whole download run with a fake Telegram (no network, no account)."""
from __future__ import annotations

import asyncio
import datetime as dt
from types import SimpleNamespace

from conftest import FakeClient, fake_message

from telethon.tl import types

from tgmedia import app, runtime, scanner
from tgmedia.models import Source
from tgmedia.progress import NullSink, set_sink
from tgmedia.settings import build_config, defaults

MB = 1024 * 1024


def doc_msg(msg_id, size, name="lecture.mp4", text="Chapter 1 notes"):
    doc = SimpleNamespace(
        id=900 + msg_id, access_hash=1, file_reference=b"", dc_id=2, mime_type="video/mp4", attributes=[]
    )
    return SimpleNamespace(
        id=msg_id,
        chat_id=-1001234567890,
        photo=None,
        document=doc,
        file=SimpleNamespace(size=size, name=name, ext=".mp4"),
        media=types.MessageMediaDocument(document=doc),
        sticker=False,
        gif=False,
        voice=False,
        video=True,
        audio=False,
        video_note=False,
        date=dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc),
        edit_date=None,
        message=text,
        entities=[],
        grouped_id=None,
        reply_to=None,
        sender_id=42,
    )


def text_msg(msg_id, text):
    return SimpleNamespace(
        id=msg_id,
        chat_id=-1001234567890,
        photo=None,
        document=None,
        file=None,
        media=None,
        date=dt.datetime(2026, 1, 2, tzinfo=dt.timezone.utc),
        edit_date=None,
        message=text,
        entities=[],
        grouped_id=None,
        reply_to=None,
        sender_id=42,
    )


def cfg_for(tmp_path, **over):
    values = defaults()
    values.update(
        links_input="https://t.me/c/1234567890/45",
        data_dir=str(tmp_path),
        history_db_path=str(tmp_path / "history.sqlite"),
        folder_template=str(tmp_path / "downloads" / "{username}_{channel_id}"),
        use_batches=False,
        use_google_drive=False,
        folder_layout="by_type",
        chunk_size_kb=1024,
    )
    values.update(over)
    return build_config(values)


def test_full_download_run(tmp_path, monkeypatch):
    set_sink(NullSink())
    data = b"d" * (1 * MB + 5)
    runtime.client = FakeClient(data)
    cfg = cfg_for(tmp_path)
    src = Source("-1001234567890", None, "Study", "study", None, None)
    messages = [(doc_msg(10, len(data)), src, False), (text_msg(11, "hello world"), src, False)]

    async def fake_channel_messages(link, cfg, gate, db):
        for m in messages:
            yield m

    monkeypatch.setattr(scanner, "channel_messages", fake_channel_messages)

    saved = asyncio.run(app.main(cfg))
    assert len(saved) == 1
    out = tmp_path / "downloads" / "study_-1001234567890" / "videos" / "lecture.mp4"
    assert out.read_bytes() == data
    # the text message was saved as messages.txt
    text_file = tmp_path / "downloads" / "study_-1001234567890" / "messages.txt"
    assert text_file.exists() and "hello world" in text_file.read_text(encoding="utf-8")
    runtime.client = None


def test_run_action_reports_where_the_files_went(tmp_path, monkeypatch):
    """The UI shows the folder, so a finished download is easy to find."""
    set_sink(NullSink())
    data = b"f" * 4096
    runtime.client = FakeClient(data)
    cfg = cfg_for(tmp_path)
    src = Source("-1001234567890", None, "Study", "study", None, None)

    async def fake_channel_messages(link, cfg, gate, db):
        yield doc_msg(40, len(data)), src, False

    monkeypatch.setattr(scanner, "channel_messages", fake_channel_messages)
    result = asyncio.run(app.run_action(cfg, "download"))
    assert len(result["saved"]) == 1
    assert result["folders"] == [str(tmp_path / "downloads" / "study_-1001234567890" / "videos")]
    runtime.client = None


def test_second_run_says_already_done(tmp_path, monkeypatch, capsys):
    set_sink(NullSink())
    data = b"e" * 2048
    client = FakeClient(data)
    runtime.client = client
    cfg = cfg_for(tmp_path)
    src = Source("-1001234567890", None, "Study", "study", None, None)

    async def fake_channel_messages(link, cfg, gate, db):
        yield doc_msg(20, len(data)), src, False

    monkeypatch.setattr(scanner, "channel_messages", fake_channel_messages)
    asyncio.run(app.main(cfg))
    first_calls = client.calls
    asyncio.run(app.main(cfg))
    assert client.calls == first_calls, "a finished file is not downloaded again"
    runtime.client = None


def test_redownload_all_fetches_everything_again(tmp_path, monkeypatch):
    set_sink(NullSink())
    data = b"r" * 5000
    runtime.client = FakeClient(data)
    cfg = cfg_for(tmp_path)
    src = Source("-1001234567890", None, "Study", "study", None, None)

    async def fake_channel_messages(link, cfg, gate, db):
        yield doc_msg(50, len(data)), src, False

    monkeypatch.setattr(scanner, "channel_messages", fake_channel_messages)
    first = asyncio.run(app.main(cfg))
    assert len(first) == 1
    again = asyncio.run(app.main(cfg))
    assert again == [], "normally the second run skips it"
    forced = asyncio.run(app.run_action(cfg, "redownload_all"))
    assert len(forced["saved"]) == 1, "redownload_all forgets the history and fetches it again"
    runtime.client = None


def test_info_only_counts_without_saving(tmp_path, monkeypatch):
    set_sink(NullSink())
    runtime.client = FakeClient(b"x" * 10)
    cfg = cfg_for(tmp_path, scan_mode="info_only")
    src = Source("-1001234567890", None, "Study", "study", None, None)

    async def fake_scan_link(link, cfg, gate):
        yield doc_msg(30, 5000), src
        yield text_msg(31, "note"), src

    monkeypatch.setattr(scanner, "scan_link", fake_scan_link)
    asyncio.run(app.main(cfg))
    assert not (tmp_path / "downloads").exists(), "info_only saves nothing"
    runtime.client = None


def test_feature_surface_is_still_there():
    """Every feature of the notebook has a home (guards against silent removal)."""
    from tgmedia import batches, clone, engine, history, pack, repair, session, study, texts

    # scan / download / clone / batches / pack / repair / study / login
    for fn in (scanner.collect, scanner.channel_messages, scanner.fresh_messages, scanner.scan_link,
               scanner.resolve_entity, scanner.get_forum_topics_map, scanner.iter_history):
        assert callable(fn)
    for fn in (engine.fast_download, engine.download_to, engine.execute_downloads, engine.run_download,
               engine.plan_downloads, engine.DcPool, engine.Speed, engine._telethon_download):
        assert callable(fn)
    for fn in (clone.run_clone, clone.compose, clone.send_media, clone.send_text, clone.group_albums):
        assert callable(fn)
    for fn in (batches.run_batches, batches.assign_codes, batches.parse_selection, batches.write_index,
               batches.batch_report, batches.code_of):
        assert callable(fn)
    for fn in (pack.deliver, pack.make_zip, pack.check_zip, pack.copy_verified, pack.finished_files):
        assert callable(fn)
    for fn in (repair.repair,):
        assert callable(fn)
    for fn in (study.study, study.parse_subjects, study.parse_ranges, study.parse_topic_plan,
               study.group_topics, study.pick_by_plan, study.show_topics, study.show_files):
        assert callable(fn)
    for fn in (session.connect, session.login_interactive, session.send_code, session.submit_code,
               session.status, session.logout):
        assert callable(fn)
    for fn in (texts.text_record, texts.export_texts):
        assert callable(fn)
    assert callable(history.open_history) and callable(history.backup_history)
    # all UI actions the notebook had
    for action in ("info", "download", "clone", "batches", "refresh", "topics", "list", "download_topic",
                   "ids", "have", "pack", "repair"):
        assert action in app.ACTIONS
