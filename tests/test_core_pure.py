"""Settings, links, names, study parsing — the pure parts."""
from __future__ import annotations

import pytest

from tgmedia import links, settings, util
from tgmedia.models import format_clean_filename, filter_reason, media_kind, media_size, category_of
from tgmedia.study import label_of, parse_ranges, parse_subjects, parse_topic_plan


# ---------------- settings ----------------
def test_defaults_are_complete_and_local():
    d = settings.defaults()
    assert d["links_input"] == "" and d["use_google_drive"] is False
    assert d["chunk_size_kb"] == 1024 and d["parallel_downloads"] == 4
    # the paths follow data_dir when they are left empty
    cfg = settings.build_config({**d, "links_input": "https://t.me/c/1/2"})
    assert str(cfg.work_dir) == d["data_dir"]
    assert cfg.folder_template == f"{d['data_dir']}/downloads/{{username}}_{{channel_id}}"
    assert str(cfg.history_db) == f"{d['data_dir']}/tg_media_history.sqlite"
    assert not cfg.folder_template.startswith("/content"), "defaults work outside Colab"


def test_drive_settings_keep_the_important_files_on_drive():
    d = settings.drive_settings("/content/drive/MyDrive/TelegramMediaTool")
    assert d["session_name"].endswith("/TelegramMediaTool/tg_session.session")
    assert d["history_db_path"].endswith("/TelegramMediaTool/tg_media_history.sqlite")
    assert d["folder_template"].startswith("/content/"), "downloads stay local"
    assert d["session_limit_gb"] == 10.0, "one run is capped at 10 GB"
    assert d["use_google_drive"] is True
    cfg = settings.build_config({**settings.defaults(), **d, "links_input": "x"})
    assert cfg.session_limit_bytes == 10 * settings.GB
    assert cfg.history_db.name == "tg_media_history.sqlite"


def test_archive_format_defaults_to_tar():
    cfg = settings.build_config({**settings.defaults(), "links_input": "x"})
    assert cfg.archive_format == "tar"
    assert settings.build_config({**settings.defaults(), "links_input": "x", "archive_format": "zip"}).archive_format == "zip"
    with pytest.raises(ValueError, match="archive_format"):
        settings.build_config({**settings.defaults(), "links_input": "x", "archive_format": "rar"})


def test_paths_follow_data_dir_when_empty(tmp_path):
    values = {**settings.defaults(), "links_input": "x", "data_dir": str(tmp_path / "new place")}
    cfg = settings.build_config(values)
    assert cfg.folder_template == str(tmp_path / "new place" / "downloads" / "{username}_{channel_id}")
    assert cfg.history_db == tmp_path / "new place" / "tg_media_history.sqlite"


def test_values_keep_their_type():
    """A <select> sends "512": it must come back as the number 512."""
    values = settings.normalize({"chunk_size_kb": "512", "dl_photos": "false", "min_mib": "1.5", "links_input": "x"})
    assert values["chunk_size_kb"] == 512 and values["dl_photos"] is False and values["min_mib"] == 1.5


def test_build_config_maps_scan_modes():
    base = settings.defaults()
    base["links_input"] = "https://t.me/c/1234567890/45"
    cfg = settings.build_config(base)
    assert cfg.text and cfg.captions and cfg.kinds  # 'selected' with everything ticked
    cfg = settings.build_config({**base, "scan_mode": "media_only"})
    assert not cfg.text and not cfg.captions
    cfg = settings.build_config({**base, "scan_mode": "messages_only"})
    assert cfg.text and not cfg.kinds
    cfg = settings.build_config({**base, "scan_mode": "everything"})
    assert cfg.kinds == settings.ALL_KINDS
    cfg = settings.build_config({**base, "scan_mode": "selected", "dl_text_messages": False})
    assert not cfg.text and not cfg.captions


def test_build_config_errors_are_plain_words():
    base = settings.defaults()
    with pytest.raises(ValueError, match="links_input is empty"):
        settings.build_config(base)
    with pytest.raises(ValueError, match="Nothing is selected"):
        settings.build_config({**base, "links_input": "x", "dl_text_messages": False,
                               **{k: False for k in ("dl_photos", "dl_videos", "dl_audio", "dl_voice_notes",
                                                     "dl_documents", "dl_animations", "dl_stickers")}})
    with pytest.raises(ValueError, match="name_regex"):
        settings.build_config({**base, "links_input": "x", "name_regex": "([a-z"})
    with pytest.raises(ValueError, match="min_mib"):
        settings.build_config({**base, "links_input": "x", "min_mib": 10, "max_mib": 1})
    with pytest.raises(ValueError, match="drive_dir"):
        settings.build_config({**base, "links_input": "x", "use_google_drive": True, "drive_dir": "/tmp/x"})
    with pytest.raises(ValueError, match="folder_template"):
        settings.build_config({**base, "links_input": "x", "folder_template": "/tmp/{nope}"})
    with pytest.raises(ValueError, match="only message numbers"):
        settings.build_config({**base, "links_input": "x", "redownload_ids": "12, abc"})


def test_require_links_false_for_pack_and_repair():
    cfg = settings.build_config(settings.defaults(), require_links=False)
    assert cfg.links == ()


def test_chunk_size_is_snapped_to_an_allowed_value():
    base = {**settings.defaults(), "links_input": "x"}
    assert settings.build_config({**base, "chunk_size_kb": 300}).chunk_size == 256 * 1024
    assert settings.build_config({**base, "chunk_size_kb": 9999}).chunk_size == 1024 * 1024
    assert settings.build_config({**base, "chunk_size_kb": 1}).chunk_size == 64 * 1024


def test_remove_history_needs_confirmation(capsys):
    base = {**settings.defaults(), "links_input": "x", "remove_history_ids": "5 6"}
    cfg = settings.build_config(base)
    assert cfg.remove_history_ids == frozenset()
    assert "IGNORED" in capsys.readouterr().out
    cfg = settings.build_config({**base, "confirm_remove_history": True})
    assert cfg.remove_history_ids == frozenset({5, 6})


def test_settings_round_trip(tmp_path):
    path = tmp_path / "s.json"
    values = settings.defaults()
    values["links_input"] = "https://t.me/c/1/2"
    settings.save(values, path)
    assert settings.load(path)["links_input"] == "https://t.me/c/1/2"
    assert settings.load(tmp_path / "missing.json") == settings.defaults()


# ---------------- links ----------------
@pytest.mark.parametrize(
    "link,kind,expected",
    [
        ("https://t.me/c/3765721254/2243", "priv_post", {"channel_id": 3765721254, "msg_id": 2243}),
        ("https://t.me/c/3765721254/2243/99", "priv_topic_post",
         {"channel_id": 3765721254, "topic_id": 2243, "msg_id": 99}),
        ("https://t.me/c/3765721254", "priv_chat", {"channel_id": 3765721254}),
        ("https://t.me/somechannel/55", "pub_post", {"entity": "somechannel", "msg_id": 55}),
        ("https://t.me/somechannel/55/7", "pub_topic_post", {"entity": "somechannel", "topic_id": 55, "msg_id": 7}),
        ("https://t.me/somechannel", "username", {"entity": "somechannel"}),
        ("@somechannel", "username", {"entity": "somechannel"}),
        ("-1001234567890", "raw_chat_id", {"raw_id": -1001234567890}),
        ("https://web.telegram.org/a/#-1001234567890", "web_chat", {"raw_id": -1001234567890}),
    ],
)
def test_detect_source_pattern(link, kind, expected):
    got_kind, info = links.detect_source_pattern(link)
    assert got_kind == kind and info == expected


def test_unknown_link_is_reported():
    assert links.detect_source_pattern("https://t.me/joinchat/abc")[0] == "unknown"
    assert links.detect_source_pattern("hello there")[0] == "unknown"


def test_whole_chat_turns_a_post_link_into_the_channel():
    assert links.whole_chat("https://t.me/c/3765721254/2243") == "https://t.me/c/3765721254"
    assert links.whole_chat("https://t.me/chan/55") == "https://t.me/chan"
    assert links.whole_chat("https://t.me/c/3765721254") == "https://t.me/c/3765721254"


def test_parse_links_dedupes():
    assert links.parse_links("a, b\na ; c") == ("a", "b", "c")


# ---------------- util ----------------
def test_human_size_and_time():
    assert util.human_size(0) == "0 B"
    assert util.human_size(1536) == "1.50 KB"
    assert util.human_size(1024**3) == "1.00 GB"
    assert util.human_time(95) == "1m 35s"
    assert util.human_time(3600) == "1h 0m"
    assert util.human_time(5) == "5s"


def test_safe_part_limits_bytes_not_characters():
    assert util.safe_part("a/b:c*d") == "a_b_c_d"
    assert len(util.safe_part("é" * 200, 10).encode()) <= 10


def test_safe_cell_blocks_spreadsheet_formulas():
    assert util.safe_cell("=1+1") == "'=1+1"
    assert util.safe_cell("plain") == "plain"
    assert util.safe_cell(None) == ""


# ---------------- file names ----------------
class _Cfg:
    clean_tags = True
    strip_chat_prefix = True
    kinds = frozenset({"video"})
    extensions = frozenset()
    regex = None
    min_mib = 0.0
    max_mib = 0.0


def test_clean_filename_removes_tags_and_spaces():
    from types import SimpleNamespace

    msg = SimpleNamespace(id=7, chat_id=-100, file=SimpleNamespace(name="[Site] Lecture 01 (720p).mp4", ext=".mp4"))
    assert format_clean_filename(msg, _Cfg()) == "Lecture_01.mp4"


def test_filter_reason_reports_the_filter():
    from types import SimpleNamespace

    from telethon.tl import types

    msg = SimpleNamespace(
        id=7, chat_id=-100, photo=None, sticker=False, gif=False, voice=False, video=True, audio=False,
        video_note=False, media=types.MessageMediaDocument(document=None),
        file=SimpleNamespace(name="a.mp4", ext=".mp4", size=10 * 1024 * 1024),
        document=SimpleNamespace(mime_type="video/mp4"),
    )
    cfg = _Cfg()
    assert media_kind(msg) == "video" and category_of(msg) == "videos"
    assert filter_reason(msg, cfg) is None
    cfg.max_mib = 1.0
    assert filter_reason(msg, cfg) == "larger than max_mib"
    cfg = _Cfg()
    cfg.kinds = frozenset({"photo"})
    assert filter_reason(msg, cfg) == "video not ticked"
    cfg = _Cfg()
    cfg.extensions = frozenset({"pdf"})
    assert filter_reason(msg, cfg) == "extension filter"


# ---------------- study parsing ----------------
def test_parse_subjects():
    assert parse_subjects("English=english,eng; Maths=math") == {
        "English": ["english", "eng"],
        "Maths": ["math"],
    }
    assert parse_subjects("Physics") == {"Physics": ["physics"]}


def test_parse_ranges_and_errors():
    assert parse_ranges("2250-2252, 2310") == [2250, 2251, 2252, 2310]
    with pytest.raises(ValueError, match="not understood"):
        parse_ranges("abc")
    with pytest.raises(ValueError, match="5000"):
        parse_ranges("1-99999")


def test_parse_topic_plan():
    topics = {1: ("A", []), 2: ("B", [])}
    assert parse_topic_plan("1:10, 2:all", topics) == {1: "10", 2: "all"}
    assert parse_topic_plan("1: 11-20", topics) == {1: "11-20"}
    with pytest.raises(ValueError, match="write topic:amount"):
        parse_topic_plan("3:10", topics)
    with pytest.raises(ValueError, match="topic_plan is empty"):
        parse_topic_plan("", topics)


def test_label_of_uses_topic_then_subject_words():
    from types import SimpleNamespace

    src = SimpleNamespace(topic="Maths_Topic")
    assert label_of(SimpleNamespace(), src, {}) == "Maths_Topic"
    src = SimpleNamespace(topic=None)
    msg = SimpleNamespace(file=None, message="Chapter 3 — trigonometry basics")
    assert label_of(msg, src, {"Maths": ["trigonometry"]}) == "Maths"
    assert label_of(msg, src, {"Maths": ["algebra"]}) == "Unsorted"
