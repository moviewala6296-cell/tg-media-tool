"""A database and session file made by the v2 notebook must keep working."""
from __future__ import annotations

import sqlite3

from tgmedia import batches, history, settings
from tgmedia.history import HistoryDB

# exactly what the v2 notebook created
V2_SCHEMA = """
CREATE TABLE history(channel_id TEXT, msg_id INTEGER, file_path TEXT, size INTEGER,
    status TEXT, ts INTEGER, PRIMARY KEY (channel_id, msg_id));
CREATE TABLE failures(channel_id TEXT, msg_id INTEGER, error TEXT, ts INTEGER,
    PRIMARY KEY (channel_id, msg_id));
CREATE TABLE texts(channel_id TEXT, msg_id INTEGER, chat_title TEXT, topic_id INTEGER, topic TEXT,
    date TEXT, edit_date TEXT, sender_id INTEGER, kind TEXT, text TEXT, text_markdown TEXT,
    entities TEXT, links TEXT, grouped_id TEXT, folder TEXT, PRIMARY KEY (channel_id, msg_id));
CREATE TABLE clones(destination TEXT, channel_id TEXT, msg_id INTEGER, status TEXT, ts INTEGER,
    PRIMARY KEY (destination, channel_id, msg_id));
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE sources(channel_id TEXT, topic_key INTEGER, num INTEGER, title TEXT, topic TEXT,
    PRIMARY KEY (channel_id, topic_key));
CREATE TABLE catalog(channel_id TEXT, msg_id INTEGER, num INTEGER, seq INTEGER, batch INTEGER,
    name TEXT, size INTEGER, delivered TEXT, PRIMARY KEY (channel_id, msg_id));
CREATE TABLE topicnums(channel_id TEXT, label TEXT, num INTEGER, PRIMARY KEY (channel_id, label));
CREATE TABLE study(channel_id TEXT, msg_id INTEGER, delivered TEXT, PRIMARY KEY (channel_id, msg_id));
CREATE TABLE scans(key TEXT PRIMARY KEY, last_id INTEGER, low_id INTEGER, complete INTEGER, scanned_at INTEGER);
CREATE TABLE scan_msgs(key TEXT, msg_id INTEGER, data BLOB, title TEXT, folder TEXT, topic_id INTEGER,
    topic TEXT, PRIMARY KEY (key, msg_id));
"""


def make_v2_db(path):
    con = sqlite3.connect(path)
    con.executescript(V2_SCHEMA)
    for col, kind in history._EXTRA_COLUMNS.items():
        con.execute(f"ALTER TABLE history ADD COLUMN {col} {kind}")
    con.execute(
        "INSERT INTO history(channel_id,msg_id,file_path,size,status,ts,media_id,kind,file_name)"
        " VALUES('-1001234567890',147,'/content/telegram_downloads/study_-1001234567890/videos/lecture.mp4',"
        "5000,'done',1700000000,'999','video','lecture.mp4')"
    )
    con.execute("INSERT INTO sources VALUES('-1001234567890',7,1,'Study','Physics')")
    con.execute("INSERT INTO catalog VALUES('-1001234567890',147,1,147,3,'lecture.mp4',5000,'yes')")
    con.execute("INSERT INTO meta VALUES('safe_mb','1.5')")          # the old learned speed cap
    con.execute("INSERT INTO meta VALUES('cooldown_until','0')")
    con.execute("INSERT INTO topicnums VALUES('-1001234567890','Physics',1)")
    con.execute("INSERT INTO scans VALUES('https://t.me/c/1234567890',500,0,1,1700000000)")
    con.commit()
    con.close()


def test_v2_database_opens_and_keeps_its_records(tmp_path):
    path = tmp_path / "tg_media_history.sqlite"
    make_v2_db(path)
    db = HistoryDB(path)  # the same migration the old notebook ran
    rows = batches.catalog_rows(db)
    assert len(rows) == 1
    assert batches.code_of(rows[0]) == "C1-B03-0147"
    assert rows[0]["state"] == "done" and rows[0]["delivered"] == "yes"
    assert rows[0]["title"] == "Study" and rows[0]["topic"] == "Physics"
    # the batch selection the user typed last time still resolves
    assert [batches.code_of(r) for r in batches.parse_selection(db, "3", "")] == ["C1-B03-0147"]
    assert [batches.code_of(r) for r in batches.parse_selection(db, "", "C1-0147")] == ["C1-B03-0147"]
    # a saved channel list is still there
    assert db.conn.execute("SELECT last_id FROM scans").fetchone()[0] == 500
    # the old learned speed cap is ignored, not obeyed
    assert db.get_meta("safe_mb") == "1.5"
    db.close()


def test_summary_line_and_describe_say_what_the_database_holds(tmp_path):
    path = tmp_path / "tg_media_history.sqlite"
    make_v2_db(path)
    db = HistoryDB(path)
    line = history.summary_line(db)
    assert str(path) in line and "1 downloaded" in line and "1 saved channel list" in line
    text = "\n".join(history.describe(db))
    assert "downloads done : 1" in text
    assert "catalogued     : 1 file(s) in 1 batch(es)" in text
    assert "saved channel lists: 1" in text
    assert "✅ complete" in text and "https://t.me/c/1234567890" in text
    db.close()


def test_describe_warns_when_no_channel_list_was_saved(tmp_path):
    db = HistoryDB(tmp_path / "fresh.sqlite")
    assert any("none — the next scan" in line for line in history.describe(db))
    db.close()


def test_v2_database_survives_a_new_run(tmp_path):
    """Adding new records to an old database keeps the old ones."""
    path = tmp_path / "tg_media_history.sqlite"
    make_v2_db(path)
    db = HistoryDB(path)
    db.set_meta("safe_mb", "9")
    db.mark_failed("-1001234567890", 200, ValueError("x"))
    assert db.ledger("-1001234567890")["done_count"] == 1
    db.close()
    db = HistoryDB(path)
    assert db.get("-1001234567890", 147)["status"] == "done"
    assert db.get_meta("safe_mb") == "9"
    db.close()


def test_v1_database_is_upgraded_with_a_backup(tmp_path):
    """A database from the very first notebook has no media_id column yet."""
    path = tmp_path / "tg_media_history.sqlite"
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE history(channel_id TEXT, msg_id INTEGER, file_path TEXT, size INTEGER,"
        " status TEXT, ts INTEGER, PRIMARY KEY (channel_id, msg_id))"
    )
    con.execute("INSERT INTO history VALUES('-1001234567890',5,'/x/a.mp4',10,'done',1)")
    con.commit()
    con.close()
    db = HistoryDB(path)
    assert "media_id" in db._columns("history")
    assert db.get("-1001234567890", 5)["status"] == "done"
    assert (tmp_path / "tg_media_history.sqlite.v1.bak").exists(), "the old file is kept as a backup"
    db.close()


def test_the_default_paths_match_the_old_colab_layout():
    """In Colab the old notebook used /content/tg_media_history.sqlite — the notebook sets the same path."""
    d = settings.defaults()
    assert d["session_name"] == "tg_session"          # -> tg_session.session, same name as v2
    cfg = settings.build_config({**d, "links_input": "x"})
    assert str(cfg.history_db).endswith("tg_media_history.sqlite")
    assert "{username}_{channel_id}" in cfg.folder_template  # same folder layout as v2


def test_settings_point_at_old_files(tmp_path):
    values = {**settings.defaults(), "links_input": "https://t.me/c/1/2"}
    values["history_db_path"] = str(tmp_path / "tg_media_history.sqlite")
    values["session_name"] = str(tmp_path / "tg_session")
    cfg = settings.build_config(values)
    assert cfg.history_db == tmp_path / "tg_media_history.sqlite"
    assert values["session_name"] == str(tmp_path / "tg_session")
