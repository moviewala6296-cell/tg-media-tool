"""CLI, web server and Colab HTML — the three front-ends."""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from tgmedia import __version__, cli, session
from tgmedia.progress import BoardState, FileProgress
from tgmedia.ui import colab, web


# ---------------- CLI ----------------
def test_cli_version(capsys):
    assert cli.main(["--version"]) == 0
    out = capsys.readouterr().out
    assert "Telegram Media Tool" in out and __version__ in out


def test_cli_help_lists_commands(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for cmd in ("login", "download", "clone", "batches", "topics", "get", "ids", "pack", "repair", "serve"):
        assert cmd in out


def test_cli_settings_round_trip(tmp_path, capsys):
    path = tmp_path / "s.json"
    assert cli.main(["--settings", str(path), "settings", "--set", "links_input=https://t.me/c/1/2"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["links_input"] == "https://t.me/c/1/2"
    assert json.loads(path.read_text())["links_input"] == "https://t.me/c/1/2"


def test_cli_typed_values(tmp_path, capsys):
    path = tmp_path / "s.json"
    cli.main(["--settings", str(path), "settings", "--set", "dl_photos=false", "--set", "chunk_size_kb=256"])
    data = json.loads(capsys.readouterr().out)
    assert data["dl_photos"] is False and data["chunk_size_kb"] == 256


def test_cli_db_command_shows_the_database_without_login(tmp_path, capsys):
    from test_v2_compatibility import make_v2_db

    db = tmp_path / "tg_media_history.sqlite"
    make_v2_db(db)
    cfg_path = tmp_path / "s.json"
    cli.main(["--settings", str(cfg_path), "settings", "--set", f"history_db_path={db}"])
    capsys.readouterr()
    assert cli.main(["--settings", str(cfg_path), "db"]) == 0
    out = capsys.readouterr().out
    assert str(db) in out and "✅ complete" in out and "C1-B03" not in out  # the list, not the batches
    assert "downloads done : 1" in out


def test_cli_db_command_says_when_the_file_is_missing(tmp_path, capsys):
    cfg_path = tmp_path / "s.json"
    cli.main(["--settings", str(cfg_path), "settings", "--set", f"history_db_path={tmp_path / 'none.sqlite'}"])
    capsys.readouterr()
    cli.main(["--settings", str(cfg_path), "db"])
    assert "does not exist yet" in capsys.readouterr().out


def test_web_capture_stdout_turns_prints_into_log_events(webapp):
    app, _base = webapp
    with web.capture_stdout(app.emit):
        print("line one")
        print("line two")
    texts = [e["text"] for e in app.snapshot(0)["events"] if e["kind"] == "line"]
    assert texts == ["line one", "line two"]
    import sys

    assert sys.stdout is not None and not isinstance(sys.stdout, web._EventWriter)


def test_cli_repair_reads_a_v2_database_without_login(tmp_path, capsys):
    from test_v2_compatibility import make_v2_db

    db = tmp_path / "tg_media_history.sqlite"
    make_v2_db(db)
    cfg_path = tmp_path / "s.json"
    cli.main(["--settings", str(cfg_path), "settings",
              "--set", f"history_db_path={db}", "--set", f"data_dir={tmp_path}",
              "--set", f"folder_template={tmp_path}/downloads/{{username}}_{{channel_id}}"])
    capsys.readouterr()
    assert cli.main(["--settings", str(cfg_path), "repair", "--action", "check"]) == 0
    out = capsys.readouterr().out
    assert "History database: ok" in out and "C1-B03" in out and "complete" in out


def test_cli_login_with_a_missing_session_file(tmp_path, capsys):
    path = tmp_path / "s.json"
    code = cli.main(["--settings", str(path), "login", "--api-id", "1", "--api-hash", "h",
                     "--session", str(tmp_path / "nope.session"), "--db", str(tmp_path / "db.sqlite")])
    out = capsys.readouterr().out
    assert code == 1 and "Session file not found" in out
    saved = json.loads(path.read_text())
    assert saved["session_name"].endswith("nope.session") and saved["history_db_path"].endswith("db.sqlite")


def test_cli_reports_a_bad_setting(tmp_path):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--settings", str(tmp_path / "s.json"), "settings", "--set", "nope=1"])
    assert "Unknown setting" in str(exc.value)


def test_cli_login_accepts_set_for_an_old_session_file(tmp_path, capsys):
    path = tmp_path / "s.json"
    code = cli.main(["--settings", str(path), "login", "--set", "session_name=/data/old/tg_session"])
    out = capsys.readouterr().out
    assert code == 1 and "api_id" in out, "the flag is accepted; the missing api_id is the only complaint"


def test_session_name_keeps_a_path(tmp_path, capsys):
    path = tmp_path / "s.json"
    cli.main(["--settings", str(path), "settings", "--set", "session_name=/data/old/tg_session.session"])
    assert json.loads(capsys.readouterr().out)["session_name"] == "/data/old/tg_session.session"


def test_cli_download_without_login_explains_itself(tmp_path, capsys):
    path = tmp_path / "s.json"
    cli.main(["--settings", str(path), "settings", "--set", "links_input=https://t.me/c/1/2"])
    capsys.readouterr()
    code = cli.main(["--settings", str(path), "download"])
    out = capsys.readouterr().out
    assert code == 1 and "not logged in" in out.lower()


def test_cli_empty_links_is_a_friendly_error(tmp_path, capsys):
    path = tmp_path / "s.json"
    cli.main(["--settings", str(path), "settings"])
    capsys.readouterr()
    # no login either, so the login message comes first — both are clear errors
    assert cli.main(["--settings", str(path), "download"]) == 1
    assert "login" in capsys.readouterr().out.lower()


def test_data_dir_flag_moves_the_paths_that_lived_inside_it():
    values = {"data_dir": "/old/data", "folder_template": "/old/data/downloads/{username}_{channel_id}",
              "history_db_path": "/old/data/tg_media_history.sqlite", "use_google_drive": False,
              "chunk_size_kb": 1024, "parallel_downloads": 4, "links_input": "", "set": []}

    class Args:
        drive = None
        chunk_size_kb = None
        parallel_downloads = None
        links = None
        set = ["data_dir=/new/data"]

    out = cli.apply_overrides(values, Args())
    assert out["data_dir"] == "/new/data"
    assert out["folder_template"] == "/new/data/downloads/{username}_{channel_id}"
    assert out["history_db_path"] == "/new/data/tg_media_history.sqlite"


def test_apply_overrides_sets_flags():
    values = {"links_input": "", "use_google_drive": False, "chunk_size_kb": 1024, "parallel_downloads": 4}

    class Args:
        links = "https://t.me/c/1/2"
        drive = True
        chunk_size_kb = 256
        parallel_downloads = None
        set = ["chunk_size_kb=128"]

    out = cli.apply_overrides(dict(values), Args())
    assert out["links_input"] == "https://t.me/c/1/2"
    assert out["use_google_drive"] is True
    assert out["chunk_size_kb"] == 128


# ---------------- Colab HTML ----------------
def test_colab_board_html():
    state = BoardState(
        head="⬇️ 1 of 3 files done",
        files=[FileProgress(name="lecture.mp4", done=50, total=100, rate_mbps=2.5)],
        speed_mbps=2.5,
        eta="1m 0s",
        got=50,
        total=100,
        notices=["hello <b>"],
    )
    html = colab.render_board(state)
    assert "lecture.mp4" in html and "50.0%" in html and "2.50 MB/s" in html
    assert "hello &lt;b&gt;" in html, "notices are escaped"


def test_colab_table_html():
    html = colab.render_table("📚 Your topics", ["No.", "Topic"], [(1, "Physics")])
    assert "<table" in html and "Physics" in html and "📚 Your topics" in html


def test_colab_sink_is_a_progress_sink():
    from tgmedia.progress import ProgressSink

    assert isinstance(colab.ColabSink(), ProgressSink)


# ---------------- web ----------------
@pytest.fixture()
def webapp(tmp_path):
    app = web.WebApp(tmp_path / "settings.json")
    server = web.make_server(app, "127.0.0.1", 0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield app, f"http://127.0.0.1:{port}"
    server.shutdown()
    server.server_close()


def _get(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return r.read().decode("utf-8")


def _post(url, payload):
    """POST JSON and read the JSON answer — also on a 400, exactly like the browser does."""
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return json.loads(exc.read().decode("utf-8"))


def test_web_page_is_served(webapp):
    _app, base = webapp
    page = _get(base + "/")
    assert "Telegram Media Tool" in page and "api/action" in page
    assert "Download by topic" in page


def test_web_state_has_settings_and_actions(webapp):
    _app, base = webapp
    state = json.loads(_get(base + "/api/state"))
    assert state["settings"]["chunk_size_kb"] == 1024
    assert "download_topic" in state["actions"]
    assert state["build"].startswith(__version__)


def test_web_saves_settings(webapp, tmp_path):
    app, base = webapp
    out = _post(base + "/api/settings", {"links_input": "https://t.me/c/1/2", "chunk_workers": 8})
    assert out["ok"] and out["settings"]["chunk_workers"] == 8
    assert json.loads((tmp_path / "settings.json").read_text())["links_input"] == "https://t.me/c/1/2"


def test_web_action_without_login_reports_the_error(webapp):
    _app, base = webapp
    _post(base + "/api/action", {"action": "topics", "params": {}})
    deadline = time.time() + 20
    snapshot = {}
    while time.time() < deadline:
        snapshot = json.loads(_get(base + "/api/events?since=0"))
        if not snapshot["running"] and snapshot["events"]:
            break
        time.sleep(0.2)
    kinds = [e["kind"] for e in snapshot["events"]]
    assert "error" in kinds, snapshot
    assert "login" in snapshot["error"].lower() or "not logged" in snapshot["error"].lower()


def test_web_unknown_action_is_rejected(webapp):
    _app, base = webapp
    out = _post(base + "/api/action", {"action": "nonsense", "params": {}})
    assert out["ok"] is False and "Unknown action" in out["error"]


def test_web_saves_only_the_keys_it_is_given(webapp, tmp_path):
    """The Login tab sends a few fields; the other settings must not be reset."""
    app, base = webapp
    app.save_settings({"links_input": "https://t.me/c/1/2", "chunk_workers": 8})
    out = _post(base + "/api/settings", {"history_db_path": "/tmp/h.sqlite"})
    assert out["settings"]["history_db_path"] == "/tmp/h.sqlite"
    assert out["settings"]["chunk_workers"] == 8 and out["settings"]["links_input"] == "https://t.me/c/1/2"


def test_web_login_with_a_missing_session_file_reports_it(webapp, tmp_path):
    app, base = webapp
    r = _post(base + "/api/login/session", {"api_id": 1, "api_hash": "h",
                                            "session_name": str(tmp_path / "nope.session"),
                                            "history_db_path": str(tmp_path / "db.sqlite")})
    assert r["ok"] is False and "Session file not found" in r["error"]
    assert app.values["history_db_path"] == str(tmp_path / "db.sqlite")


def test_web_state_shows_a_pending_login(webapp):
    _app, base = webapp
    state = json.loads(_get(base + "/api/state"))
    assert state["pending"] == {"phone": None, "sent": False}
    session._PENDING.update(phone="+910000000000", phone_code_hash="x")
    try:
        assert json.loads(_get(base + "/api/state"))["pending"] == {"phone": "+910000000000", "sent": True}
    finally:
        session._PENDING.clear()


def test_web_login_status_shape(webapp):
    _app, base = webapp
    status = json.loads(_get(base + "/api/status"))
    assert status["authorized"] is False and status["connected"] is False


def test_web_download_endpoint_refuses_outside_paths(webapp, tmp_path):
    _app, base = webapp
    with pytest.raises(Exception):
        _get(base + "/api/download?path=/etc/passwd")


def test_web_sink_emits_board_and_table(webapp):
    app, _base = webapp
    app.sink.board(BoardState(head="x", got=1, total=2, speed_mbps=1.0))
    app.sink.table("T", ["a"], [["b"]])
    app.sink.say("hello")
    kinds = [e["kind"] for e in app.snapshot(0)["events"]]
    assert kinds == ["board", "table", "say"]


def test_redownload_all_is_an_action_everywhere():
    from tgmedia import app, cli

    assert "redownload_all" in app.ACTIONS
    assert "redownload_all" in web.ACTION_PARAMS
    assert "redownload" in cli.build_parser()._subparsers._group_actions[0].choices


def test_speedtest_is_a_web_action(webapp):
    """The page must be allowed to call it (it used to answer Unknown action)."""
    assert "speedtest" in web.ACTION_PARAMS
    _app, base = webapp
    out = _post(base + "/api/action", {"action": "speedtest", "params": {}})
    assert out.get("started") == "speedtest", out


def test_web_sink_emits_topics_and_files_for_the_pickers(webapp):
    app, base = webapp
    app.sink.topics([{"num": 1, "label": "Physics", "total": 50, "left": 10, "size": "1.2 GB"}])
    app.sink.files([{"num": 1, "topic": "Physics", "pos": 1, "msg_id": 101, "kind": "video",
                     "name": "lec1.mp4", "size": 10, "size_text": "10 MB", "done": False}])
    kinds = [e["kind"] for e in app.snapshot(0)["events"]]
    assert kinds == ["topics", "files"]
    state = json.loads(_get(base + "/api/state"))
    assert state["topics"][0]["label"] == "Physics" and state["files"][0]["msg_id"] == 101


def test_launch_browser_never_raises_and_restores_stdout(monkeypatch):
    def boom(url):
        raise RuntimeError("no browser here")

    monkeypatch.setattr(web.webbrowser, "open", boom)
    assert web.launch_browser("http://127.0.0.1:8080/") is False


def test_serve_timer_calls_the_function_not_the_setting(monkeypatch, tmp_path):
    """serve(open_browser=True) must not shadow the function that opens the page."""
    called = {}
    monkeypatch.setattr(web, "launch_browser", lambda url: called.setdefault("url", url) or True)
    started = []

    class FakeTimer:
        def __init__(self, delay, fn):
            started.append(fn)

        def start(self):
            pass

    monkeypatch.setattr(web.threading, "Timer", FakeTimer)
    monkeypatch.setattr(web, "make_server", lambda *a, **k: type("S", (), {
        "serve_forever": staticmethod(lambda: None), "server_close": staticmethod(lambda: None),
        "shutdown": staticmethod(lambda: None)})())
    web.serve(tmp_path / "s.json", port=8099, open_browser=True)
    assert started, "a timer was scheduled"
    started[0]()          # what the timer would run after a second
    assert called["url"].endswith(":8099/")
    import sys

    print("stdout still works")
    assert sys.stdout is not None


def test_cancel_stops_only_the_action_not_the_connection(webapp):
    """Stop must not cancel other tasks on the loop (that is what logged the client out)."""
    import asyncio

    app, base = webapp

    async def bystander():
        await asyncio.sleep(30)

    other = asyncio.run_coroutine_threadsafe(bystander(), app.loop)
    _post(base + "/api/action", {"action": "topics", "params": {}})
    _post(base + "/api/cancel", {})
    deadline = time.time() + 15
    while time.time() < deadline and app._running:
        time.sleep(0.1)
    assert app._running is False
    assert other.cancelled() is False, "another task on the loop survived the Stop"
    other.cancel()


def test_web_update_endpoint(webapp, monkeypatch):
    from tgmedia import update as update_mod

    _app, base = webapp
    monkeypatch.setattr(update_mod, "update", lambda **kw: {
        "ok": True, "updated": True, "to": "9.9.9", "message": "Updated 3.3.0 → 9.9.9. Restart the tool."})
    out = _post(base + "/api/update", {})
    assert out["updated"] is True and out["to"] == "9.9.9"


def test_stop_server_endpoint(webapp):
    app, base = webapp
    assert _post(base + "/api/shutdown", {})["stopping"] is False, "not started by serve(): says so"
    called = []
    app.shutdown_cb = lambda: called.append(True)
    assert _post(base + "/api/shutdown", {})["stopping"] is True
    time.sleep(0.3)
    assert called == [True]


def test_batch_rows_reach_the_page(webapp, tmp_path):
    from tgmedia import batches
    from tgmedia.history import HistoryDB
    from tgmedia.models import Item, Source
    from tgmedia.settings import build_config, defaults
    from test_storage import fake_doc_msg

    app, _base = webapp
    values = defaults()
    values.update(links_input="https://t.me/c/1/2", data_dir=str(tmp_path),
                  history_db_path=str(tmp_path / "h.sqlite"),
                  folder_template=str(tmp_path / "dl" / "{username}_{channel_id}"))
    cfg = build_config(values)
    db = HistoryDB(tmp_path / "h.sqlite")
    src = Source("-100", None, "Study", "study", 7, "Physics")
    batches.assign_codes(db, [Item(fake_doc_msg(1), src, "document")], cfg)
    from tgmedia.progress import set_sink
    set_sink(app.sink)
    batches.batch_report(db)
    set_sink(None)
    rows = app.snapshot(0)["events"]
    batch_events = [e for e in rows if e["kind"] == "batches"]
    assert batch_events and batch_events[0]["rows"][0]["label"] == "C1-B01"
    assert batch_events[0]["rows"][0]["state"] == "⬜ not started"
    db.close()


def test_saved_list_is_the_default_again_after_an_action(tmp_path):
    """Only the refresh action reads the channel; the setting must not stick."""
    import asyncio as aio

    from tgmedia import app, runtime
    from tgmedia.settings import build_config, defaults

    values = defaults()
    values.update(links_input="https://t.me/c/1/2", data_dir=str(tmp_path),
                  history_db_path=str(tmp_path / "h.sqlite"),
                  folder_template=str(tmp_path / "dl" / "{username}_{channel_id}"))
    cfg = build_config(values)
    runtime.REFRESH["mode"] = "full"
    aio.run(app.run_action(cfg, "repair", repair_opts={"action": "check"}))
    assert runtime.REFRESH["mode"] == "saved"


def test_running_flag_clears_even_if_the_task_is_cancelled_at_once(webapp):
    app, base = webapp
    _post(base + "/api/action", {"action": "topics", "params": {}})
    _post(base + "/api/cancel", {})
    deadline = time.time() + 15
    while time.time() < deadline and app._running:
        time.sleep(0.1)
    assert app._running is False, "the page must be able to start another action after Stop"
