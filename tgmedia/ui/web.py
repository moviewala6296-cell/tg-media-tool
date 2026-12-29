"""Local web UI — standard library only (http.server), no extra packages.

    python run.py serve            # then open http://127.0.0.1:8080
    python run.py serve --port 9000

The page talks to four endpoints:

    GET  /api/state          settings + version + login status
    POST /api/settings       save the settings file
    POST /api/login[/code]   phone → code → logged in
    POST /api/action         run one command on the background event loop
    GET  /api/events?since=N progress events (polled by the page)
"""
from __future__ import annotations

import asyncio
import io
import json
import mimetypes
import os
import sys
import threading
import webbrowser
from contextlib import contextmanager
from concurrent.futures import Future
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .. import BUILD, __version__, app, runtime, session
from .. import settings as sm
from ..progress import ProgressSink

#: which params each action accepts (anything else in the request is ignored)
ACTION_PARAMS = {
    "info": (),
    "download": (),
    "clone": (),
    "batches": ("batches", "files", "batches_per_run", "plan_only", "force"),
    "refresh": (),
    "topics": (),
    "list": ("topic_plan",),
    "download_topic": ("topic_plan", "subjects", "force"),
    "ids": ("message_ids", "subjects", "force"),
    "have": ("topic_plan",),
    "pack": ("pack",),
    "repair": ("repair_opts",),
    "speedtest": (),
    "redownload_all": (),
}


class _EventWriter(io.TextIOBase):
    """Turns printed lines into log events, so a run's summary shows on the page."""

    def __init__(self, emit):
        self.emit = emit
        self._buf = ""

    def write(self, text):
        self._buf += text
        while "\n" in self._buf:
            line, _, self._buf = self._buf.partition("\n")
            if line.strip():
                self.emit("line", text=line.rstrip())
        return len(text)

    def flush(self):
        pass


@contextmanager
def capture_stdout(emit):
    """Send everything printed inside the block to `emit` instead of the console."""
    old, sys.stdout = sys.stdout, _EventWriter(emit)
    try:
        yield
    finally:
        sys.stdout = old


class WebSink(ProgressSink):
    """Turns every core event into a JSON event the page can draw."""

    def __init__(self, web: "WebApp"):
        self.web = web

    def say(self, text: str):
        self.web.emit("say", text=text)

    def line(self, text: str = ""):
        self.web.emit("line", text=text)

    def board(self, state):
        self.web.emit(
            "board",
            head=state.head,
            speed=round(state.speed_mbps, 2),
            eta=state.eta,
            pause=round(state.pause_sec, 1),
            pace=round(state.pace_mbps, 1),
            got=state.got,
            total=state.total,
            pct=round(state.pct, 1),
            files=[
                {"name": f.name, "pct": round(f.pct, 1), "done": f.done, "total": f.total,
                 "rate": round(f.rate_mbps, 2), "idle": round(f.idle_sec, 1), "paused": f.paused}
                for f in state.files
            ],
        )

    def table(self, title, header, rows):
        self.web.emit("table", title=title, header=[str(h) for h in header], rows=[[str(c) for c in r] for r in rows])

    def topics(self, rows):
        self.web.topics = list(rows)
        self.web.emit("topics", rows=self.web.topics)

    def files(self, rows):
        self.web.files = list(rows)
        self.web.emit("files", rows=self.web.files)

    def batches(self, rows):
        self.web.batches = list(rows)
        self.web.emit("batches", rows=self.web.batches)


class WebApp:
    """Holds the settings, one background event loop and the running task."""

    def __init__(self, settings_path: str | Path = sm.SETTINGS_FILE):
        self.settings_path = Path(settings_path)
        self.values = sm.load(self.settings_path)
        self.events: list = []
        self._lock = threading.Lock()
        self._running = False
        self._action = None
        self._params: dict = {}
        self._error = None
        self._result = None
        self._task = None           # the one running action
        self.shutdown_cb = None     # set by serve(): stops the HTTP server
        self.topics: list = []      # the last "📚 Your topics" table (the picker reads it)
        self.files: list = []       # the last "📋 Files" list (the checkboxes read it)
        self.batches: list = []     # the last "🗂️ BATCHES" table (the download buttons read it)
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, name="tgmedia-loop", daemon=True).start()
        self.sink = WebSink(self)

    # ----- events -----
    def emit(self, kind: str, **data):
        with self._lock:
            self.events.append({"i": len(self.events), "kind": kind, **data})
            if len(self.events) > 2000:  # keep memory small
                self.events = self.events[-1000:]

    def snapshot(self, since: int = 0) -> dict:
        with self._lock:
            events = [e for e in self.events if e["i"] >= since]
        return {
            "events": events,
            "running": self._running,
            "action": self._action,
            "error": self._error,
            "result": self._result,
            "last": self.events[-1]["i"] + 1 if self.events else 0,
        }

    # ----- state -----
    def state(self) -> dict:
        return {
            "version": __version__,
            "build": BUILD,
            "settings": self.values,
            "defaults": sm.defaults(),
            "actions": list(app.ACTIONS),
            "action_params": {k: list(v) for k, v in ACTION_PARAMS.items()},
            "running": self._running,
            "pending": session.pending_login(),
            "topics": self.topics,
            "files": self.files,
            "batches": self.batches,
        }

    # ----- settings -----
    def save_settings(self, values: dict) -> dict:
        """Merge the given keys into the settings (a partial update keeps the rest)."""
        merged = dict(self.values)
        merged.update({k: v for k, v in (values or {}).items() if k in merged})
        self.values = sm.normalize(merged)
        sm.save(self.values, self.settings_path)
        return self.values

    # ----- login -----
    def _call(self, coro, timeout=None):
        """Run a coroutine on the background loop and wait for it."""
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def _save_login_fields(self, payload: dict):
        """Keep what the Login tab was given: api_id, api_hash, the session file and the database."""
        fields = ("api_id", "api_hash", "session_name", "history_db_path")
        self.save_settings({k: payload[k] for k in fields if str(payload.get(k, "")).strip() != ""})

    def login_send(self, payload: dict) -> dict:
        self._save_login_fields(payload)
        api = sm.normalize(self.values)
        return self._call(session.send_code(api["api_id"], api["api_hash"], api["session_name"], payload.get("phone")), 90)

    def login_session(self, payload: dict) -> dict:
        """Log in with a .session file: api_id + api_hash + the file path, nothing else."""
        self._save_login_fields(payload)
        api = sm.normalize(self.values)
        return self._call(session.login_with_session(api["api_id"], api["api_hash"], api["session_name"]), 120)

    def login_code(self, payload: dict) -> dict:
        return self._call(session.submit_code(payload.get("code"), payload.get("password")), 90)

    def login_status(self) -> dict:
        return self._call(session.status(), 60)

    # ----- actions -----
    def submit(self, action: str, params: dict) -> dict:
        if action not in ACTION_PARAMS:
            raise ValueError(f"Unknown action {action!r}")
        if self._running:
            raise RuntimeError("Something is already running — wait for it or press Stop.")
        self._running, self._action, self._error, self._result = True, action, None, None
        self.events = []
        self._params = {k: params.get(k) for k in ACTION_PARAMS[action] if k in (params or {})}
        self.loop.call_soon_threadsafe(self._start, action, self._params)
        return {"started": action}

    def _start(self, action: str, params: dict):
        """Create the task on the loop thread and clear `running` when it really ends."""
        self._task = asyncio.ensure_future(self._work(action, params))
        self._task.add_done_callback(self._finished)

    def _finished(self, _task):
        self._running, self._task = False, None

    def update_code(self) -> dict:
        """Pull the newest version from GitHub (settings, session, history untouched)."""
        from .. import update as update_mod

        try:
            return update_mod.update()
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def stop_server(self) -> dict:
        """Stop the web server itself (the page is closing)."""
        self._running = False
        if self.shutdown_cb:
            threading.Thread(target=self.shutdown_cb, daemon=True).start()
            if self.loop.is_running():
                self.loop.call_soon_threadsafe(self.loop.stop)
            return {"stopping": True}
        return {"stopping": False, "error": "the server was not started by serve()"}

    def cancel(self) -> dict:
        """Stop the running action — only that task, never the Telegram connection."""
        if self._running and self.loop.is_running():
            self.loop.call_soon_threadsafe(self._cancel_tasks)
        return {"cancelled": True}

    def _cancel_tasks(self):
        task = self._task
        if task is not None and not task.done():
            task.cancel()

    async def _work(self, action: str, params: dict):
        from ..progress import set_sink

        set_sink(self.sink)
        try:
            with capture_stdout(self.emit):
                await self._run_action()
        except asyncio.CancelledError:
            self._error = "Stopped by you."
            self.emit("error", text="🛑 Stopped by you. Finished files and partial progress are saved.")
        except Exception as exc:  # shown on the page, never swallowed
            self._error = f"{type(exc).__name__}: {exc}"
            self.emit("error", text=f"❌ {self._error}")
        finally:
            self._running = False

    async def _run_action(self):
        """Connect, validate the settings and run the chosen action."""
        action, params = self._action, self._params
        api = sm.normalize(self.values)
        await session.connect(api["api_id"], api["api_hash"], api["session_name"])
        cfg = sm.build_config(self.values, require_links=action not in ("pack", "repair"))
        if action == "refresh":
            runtime.REFRESH["mode"] = "full" if params.pop("full_rescan", False) else "new"
        result = await app.run_action(cfg, action, **params)
        self._result = {"saved": result.get("saved") or [], "folders": result.get("folders") or []}
        self.emit("done", saved=len(self._result["saved"]), folders=self._result["folders"])


# ---------------- HTTP ----------------
class Handler(BaseHTTPRequestHandler):
    server_version = "TelegramMediaTool/" + __version__
    web: WebApp = None  # set by serve()

    # ----- helpers -----
    def _send(self, code: int, body: bytes, ctype: str = "application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, code: int = 200):
        self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"))

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            return {}

    def log_message(self, fmt, *args):  # quiet console
        pass

    # ----- routes -----
    def do_GET(self):
        url = urlparse(self.path)
        query = parse_qs(url.query)
        try:
            if url.path in ("/", "/index.html"):
                self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            elif url.path == "/api/state":
                self._json(self.web.state())
            elif url.path == "/api/status":
                self._json(self.web.login_status())
            elif url.path == "/api/events":
                self._json(self.web.snapshot(int((query.get("since") or ["0"])[0])))
            elif url.path == "/api/download":
                self._send_file((query.get("path") or [""])[0])
            else:
                self._json({"error": "not found"}, 404)
        except Exception as exc:  # a bad request must never kill the server
            self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)

    def do_POST(self):
        url = urlparse(self.path)
        body = self._body()
        try:
            if url.path == "/api/settings":
                self._json({"ok": True, "settings": self.web.save_settings(body)})
            elif url.path == "/api/login":
                self._json(self.web.login_send(body))
            elif url.path == "/api/login/session":
                self._json(self.web.login_session(body))
            elif url.path == "/api/login/code":
                self._json(self.web.login_code(body))
            elif url.path == "/api/action":
                self._json(self.web.submit(body.get("action", ""), body.get("params") or {}))
            elif url.path == "/api/cancel":
                self._json(self.web.cancel())
            elif url.path == "/api/shutdown":
                self._json(self.web.stop_server())
            elif url.path == "/api/update":
                self._json(self.web.update_code())
            else:
                self._json({"error": "not found"}, 404)
        except Exception as exc:
            self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 400)

    # ----- file download (only files this tool produced) -----
    def _send_file(self, raw: str):
        allowed = [Path(self.web.values.get("data_dir") or sm.data_dir())]
        template = str(self.web.values.get("folder_template") or "")
        if template:
            allowed.append(Path(template.split("{")[0]))
        path = Path(raw).expanduser().resolve()
        if not path.is_file() or not any(str(path).startswith(str(a.resolve())) for a in allowed):
            self._json({"error": "file not available"}, 404)
            return
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(path.stat().st_size))
        self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
        self.end_headers()
        with open(path, "rb") as fh:
            while chunk := fh.read(1 << 20):
                self.wfile.write(chunk)


def make_server(web: WebApp, host="127.0.0.1", port=8080) -> ThreadingHTTPServer:
    """Build the HTTP server (tests use this directly)."""
    handler = type("BoundHandler", (Handler,), {"web": web})
    ThreadingHTTPServer.allow_reuse_address = True
    return ThreadingHTTPServer((host, port), handler)


def launch_browser(url: str) -> bool:
    """Open the page in the default browser without its startup noise on our terminal.

    Chromium prints "Opening in existing browser session." and zygote errors on stderr when
    another window is open; that is harmless but looks like a crash, so it is silenced here.
    """
    try:
        with open(os.devnull, "wb") as null:
            saved = (os.dup(1), os.dup(2))
            try:
                os.dup2(null.fileno(), 1)
                os.dup2(null.fileno(), 2)
                return bool(webbrowser.open(url))
            finally:
                os.dup2(saved[0], 1)
                os.dup2(saved[1], 2)
                os.close(saved[0])
                os.close(saved[1])
    except Exception:  # no browser, no display — the URL is printed anyway
        return False


def serve(settings_path: str | Path = sm.SETTINGS_FILE, host="127.0.0.1", port=8080, open_browser=True):
    """Start the web UI and block until Ctrl+C."""
    web = WebApp(settings_path)
    from ..logs import configure

    configure(Path(str(web.values.get("data_dir") or ".")) / "tgmedia.log")
    server = make_server(web, host, port)
    web.shutdown_cb = server.shutdown
    url = f"http://{host}:{port}/"
    print(f"🌐 Telegram Media Tool {BUILD}\n   open {url}   (Ctrl+C, or the ⏻ button in the page)", flush=True)
    if open_browser:
        threading.Timer(1.0, lambda: launch_browser(url)).start()   # the setting is the bool above
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n👋 Stopped.")
    finally:
        server.server_close()
    return server


# ---------------- the page ----------------
PAGE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Telegram Media Tool</title>
<style>
:root{--bg:#0e1116;--card:#161a22;--line:#242a36;--text:#e7eaf0;--muted:#8b94a8;--accent:#4c8dff;--ok:#3fb950;--warn:#e3b341;--err:#f85149;--radius:12px}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Inter,sans-serif}
header{display:flex;align-items:center;gap:12px;padding:14px 20px;border-bottom:1px solid var(--line);position:sticky;top:0;background:rgba(14,17,22,.92);backdrop-filter:blur(8px);z-index:5}
h1{font-size:16px;margin:0;font-weight:600;letter-spacing:.2px}
.pill{margin-left:auto;padding:5px 11px;border-radius:999px;border:1px solid var(--line);font-size:12px;color:var(--muted)}
.pill.on{color:var(--ok);border-color:#1f4a2c;background:#0f2417}
nav{display:flex;gap:6px;padding:10px 20px;border-bottom:1px solid var(--line);overflow:auto}
nav button{background:none;border:1px solid transparent;color:var(--muted);padding:7px 14px;border-radius:999px;cursor:pointer;font-size:13px}
nav button:hover{color:var(--text)}
nav button.active{background:var(--card);border-color:var(--line);color:var(--text)}
main{padding:20px;max-width:1100px;margin:0 auto}
section{display:none}section.active{display:block}
h2{font-size:13px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);margin:22px 0 10px;font-weight:600}
h2:first-child{margin-top:0}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);padding:12px 14px}
label{display:block;font-size:12px;color:var(--muted);margin-bottom:4px}
input,select,textarea{width:100%;background:#0f131a;border:1px solid var(--line);border-radius:8px;color:var(--text);padding:8px 10px;font:inherit}
textarea{min-height:70px;resize:vertical}
input[type=checkbox]{width:auto;accent-color:var(--accent);transform:scale(1.15);margin-right:8px}
.check{display:flex;align-items:center;gap:2px;padding:9px 12px;background:var(--card);border:1px solid var(--line);border-radius:10px;font-size:13px;cursor:pointer}
.check span{color:var(--text)}
button.act{width:100%;text-align:left;background:var(--card);border:1px solid var(--line);border-radius:var(--radius);padding:13px 15px;color:var(--text);cursor:pointer;font:inherit;transition:.12s}
button.act:hover{border-color:#3b5b9a;transform:translateY(-1px)}
button.act.on{border-color:var(--accent);background:#182234;box-shadow:0 0 0 1px var(--accent) inset}
button.act small{display:block;color:var(--muted);font-size:12px;margin-top:3px}
button.act:disabled{opacity:.45;cursor:not-allowed;transform:none}
button.primary{background:var(--accent);border-color:var(--accent);color:#06121f;font-weight:600;border-radius:10px;padding:10px 18px;cursor:pointer;border-style:solid;font:inherit;width:auto}
button.primary:disabled{opacity:.45;cursor:not-allowed}
button.ghost{background:none;border:1px solid var(--line);color:var(--text);border-radius:10px;padding:10px 16px;cursor:pointer;font:inherit}
button.tiny{background:none;border:1px solid var(--line);color:var(--muted);border-radius:8px;padding:5px 10px;cursor:pointer;font:inherit;font-size:12px}
button.tiny:hover{color:var(--text);border-color:var(--accent)}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:14px}
#log{background:#0b0e13;border:1px solid var(--line);border-radius:var(--radius);padding:12px 14px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px;height:46vh;overflow:auto;white-space:pre-wrap}
#log .err{color:var(--err)}#log .ok{color:var(--ok)}#log .dim{color:var(--muted)}
.bar{background:#1b2029;border-radius:6px;height:8px;overflow:hidden;width:100%;margin:4px 0 2px}
.bar>i{display:block;height:8px;background:var(--ok);width:0}
table.mini{width:100%;border-collapse:collapse;font-size:12.5px;margin-top:6px}
table.mini td,table.mini th{padding:5px 8px;text-align:left;border-bottom:1px solid var(--line)}
table.mini th{position:sticky;top:0;background:var(--card)}
#board{margin-top:12px}
.boardbox{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);padding:12px 14px}
.boardbox .top{display:flex;gap:12px;align-items:baseline;flex-wrap:wrap}
.boardbox b{font-size:14px}
.boardbox .sp{color:var(--ok);font-weight:600}
.boardbox .x{margin-left:auto;background:none;border:1px solid var(--line);color:var(--muted);border-radius:8px;padding:2px 9px;cursor:pointer;font:inherit}
.boardbox .x:hover{color:var(--err);border-color:var(--err)}
footer{padding:16px 20px;color:var(--muted);font-size:12px;text-align:center}
.hint{color:var(--muted);font-size:12px;margin-top:8px}
.toolbar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:14px}
.toolbar input{max-width:280px}
.toolbar .hint{margin-top:0}
.groups{display:grid;grid-template-columns:repeat(auto-fit,minmax(390px,1fr));gap:14px;align-items:start}
.group{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);padding:14px 16px}
.group h3{margin:0;font-size:13.5px;font-weight:600}
.group .sub{color:var(--muted);font-size:12px;margin:2px 0 10px}
details.group{padding:0}
details.group>summary{cursor:pointer;list-style:none;display:flex;gap:10px;align-items:baseline;padding:13px 16px}
details.group>summary::-webkit-details-marker{display:none}
details.group>summary:before{content:"▸";color:var(--muted)}
details.group[open]>summary:before{content:"▾"}
details.group>summary b{font-size:13.5px;font-weight:600}
details.group>summary .sub{margin:0}
details.group .fields{padding:0 16px 12px;border-top:1px solid var(--line)}
.field{display:flex;align-items:center;gap:14px;padding:9px 0}
.field + .field{border-top:1px solid var(--line)}
.field .name{flex:1;min-width:0}
.field .name b{display:block;font-weight:500;font-size:13px}
.field .name small{color:var(--muted);font-size:11px;font-family:ui-monospace,Menlo,monospace}
.field .ctl{flex:0 0 170px}
.field .ctl input,.field .ctl select{padding:6px 9px;font-size:13px}
.field.wide{flex-direction:column;align-items:stretch;gap:8px}
.field.wide .ctl{flex:none}
.group.hide{display:none}
.switch{position:relative;display:inline-block;width:42px;height:24px;cursor:pointer}
.switch input{opacity:0;width:0;height:0;position:absolute}
.switch i{position:absolute;inset:0;background:#2a3040;border-radius:999px;transition:.15s}
.switch i:before{content:"";position:absolute;width:18px;height:18px;left:3px;top:3px;background:#8b94a8;border-radius:50%;transition:.15s}
.switch input:checked + i{background:var(--accent)}
.switch input:checked + i:before{transform:translateX(18px);background:#fff}
.switch input:focus-visible + i{outline:2px solid var(--accent);outline-offset:2px}
.picker{display:grid;gap:6px;margin-top:8px}
.prow{display:flex;align-items:center;gap:10px;padding:7px 10px;background:#0f131a;border:1px solid var(--line);border-radius:9px}
.prow .num{color:var(--muted);font-size:12px;min-width:26px}
.prow .nm{flex:1;min-width:0;font-size:13px}
.prow .meta{color:var(--muted);font-size:11.5px}
.prow input{width:110px;padding:5px 8px;font-size:13px}
.prow.on{border-color:var(--accent);background:#182234}
.flbar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:8px 0}
.flbar select,.flbar input{padding:6px 8px;font-size:12.5px;width:auto}
.flbar input[type=number]{width:74px}
.flwrap{max-height:46vh;overflow:auto;border:1px solid var(--line);border-radius:10px;margin-top:6px}
.flwrap table{margin:0}
.flwrap td,.flwrap th{padding:6px 8px}
td.pickcell{width:34px}
tr.sel{background:#152033}
@media(max-width:640px){main{padding:14px}header{padding:12px 14px}.groups{grid-template-columns:1fr}.field{flex-wrap:wrap}.field .ctl{flex:1 1 100%}.prow .meta{display:none}}
</style></head>
<body>
<header>
  <h1>📥 Telegram Media Tool</h1>
  <span class="pill" id="who">checking…</span>
  <button class="tiny" id="updateApp" title="Download the newest version from GitHub">⟳ Update</button>
  <button class="tiny" id="stopServer" title="Stop the web server">⏻ Stop server</button>
</header>
<nav>
  <button data-tab="actions" class="active">Actions</button>
  <button data-tab="settings">Settings</button>
  <button data-tab="login">Login</button>
  <button data-tab="log">Output</button>
</nav>
<main>
<section id="tab-actions" class="active">
  <h2>What do you want to do?</h2>
  <div class="grid" id="actions"></div>
  <div class="card" id="params" style="margin-top:14px"></div>
  <div class="row">
    <button class="primary" id="run">▶ Run</button>
    <button class="ghost" id="stop" disabled>■ Stop</button>
    <span class="hint" id="runhint"></span>
  </div>
  <div id="board"></div>
</section>
<section id="tab-settings">
  <div class="toolbar">
    <input id="sSearch" placeholder="Search a setting…" autocomplete="off">
  </div>
  <div id="settingsForm" class="groups"></div>
  <div class="row"><button class="primary" id="save">💾 Save settings</button>
    <span class="hint" id="saved"></span></div>
</section>
<section id="tab-login">
  <h2>Account</h2>
  <div class="grid">
    <div class="card"><label>api_id</label><input id="lg_api_id" type="number" placeholder="1234567"></div>
    <div class="card"><label>api_hash</label><input id="lg_api_hash" placeholder="from my.telegram.org"></div>
    <div class="card"><label>History database (optional)</label><input id="lg_db" placeholder="/home/you/Downloads/tg_media_history.sqlite"></div>
  </div>

  <h2>Have a .session file? — log in with it</h2>
  <div class="card">
    <label>Session file — the full path to your .session file</label>
    <input id="lg_session" placeholder="/home/you/Downloads/tg_session.session">
    <div class="row"><button class="primary" id="loginSession">🔓 Log in with this session</button>
      <span class="hint" id="sessionHint"></span></div>
    <p class="hint">Only api_id and api_hash are needed — no phone, no code. The file is used where it is; nothing is copied.</p>
  </div>

  <h2>Or log in with your phone — this creates a new session</h2>
  <div class="grid">
    <div class="card"><label>Phone (with country code)</label><input id="lg_phone" placeholder="+919876543210"></div>
    <div class="card"><label>Code from Telegram</label><input id="lg_code" inputmode="numeric"></div>
    <div class="card"><label>Two-step password (only if you have one)</label><input id="lg_pass" type="password"></div>
  </div>
  <div class="row"><button class="primary" id="sendCode">📨 Send code</button>
    <button class="primary" id="doLogin" disabled>✅ Log in</button>
    <span class="hint" id="loginHint"></span></div>
  <p class="hint">Get api_id / api_hash at my.telegram.org → API development tools. They are saved in your settings file on this computer only.</p>
</section>
<section id="tab-log">
  <div class="row" style="margin-top:0"><button class="ghost" id="clearLog">Clear</button></div>
  <div id="log"></div>
</section>
</main>
<footer id="build"></footer>
<script>
const ACTIONS = [
  {id:'refresh', label:'🔄 Refresh list (new posts)', hint:'Read the channel again — the only action that does', params:['full_rescan']},
  {id:'topics', label:'📚 Show my topics', hint:'Numbered topics with counts and size', params:[]},
  {id:'list', label:'📋 List files in topics', hint:'Filter and pick files from the list', params:['topic_pick_list']},
  {id:'download_topic', label:'⬇️ Download by topic', hint:'Choose a topic and how many files', params:['topic_pick']},
  {id:'ids', label:'🔢 Download message IDs', hint:'2250-2300, 2310 or post links', params:['message_ids']},
  {id:'have', label:'✅ I already have these', hint:'Mark them done so they are skipped', params:['topic_pick_have']},
  {id:'batches', label:'🗂️ Next batch', hint:'Download the next planned batch', params:['batches_per_run']},
  {id:'batches', label:'🎯 Batch / file codes', hint:'3 · 5-7 · C1-0147', params:['batches','files']},
  {id:'batches', label:'👀 Show batches', hint:'List batches and write index.csv', params:['plan_only']},
  {id:'download', label:'⬇️ Download (no batches)', hint:'Everything matching the settings', params:[]},
  {id:'redownload_all', label:'♻️ Redownload everything', hint:'Forget the history and fetch every file again', params:['redownload_confirm']},
  {id:'clone', label:'📤 Clone to another chat', hint:'run_mode=clone: reupload or forward', params:[]},
  {id:'info', label:'📊 Info only', hint:'Count what the links hold, save nothing', params:[]},
  {id:'speedtest', label:'⏱ Check download speed', hint:'One short test — Telegram limit or your network?', params:[]},
  {id:'pack', label:'📦 ZIP and deliver', hint:'Pack finished batches and copy them', params:['pack_what','pack_batches','pack_send']},
  {id:'repair', label:'🩺 Check and repair', hint:'History health, lost files, test ZIPs', params:['repair_action','repair_batches','repair_confirm']},
];
const SELECTS = {
  run_mode:['download','clone'],
  scan_mode:['selected','media_only','messages_only','everything','info_only'],
  text_format:['both','txt','json'],
  download_order:['oldest_first','newest_first'],
  folder_layout:['by_type','single'],
  clone_method:['reupload','forward'],
  chunk_size_kb:[64,128,256,512,1024],
};
const GROUPS = [
  {t:'Source', s:'what to read', keys:['links_input']},
  {t:'Mode', s:'download or clone', keys:['run_mode','scan_mode']},
  {t:'What to save', s:'text, captions and media types', keys:['dl_text_messages','include_captions','text_format','dl_photos','dl_videos','dl_audio','dl_voice_notes','dl_documents','dl_animations','dl_stickers']},
  {t:'Topic', s:'forum groups', keys:['target_topic_id','target_topic_name']},
  {t:'Batches', s:'files get codes like C1-B03-0147', keys:['use_batches','batch_gb']},
  {t:'Without batches', s:'used only when batches are off', keys:['session_limit_gb','download_order','show_ledger','redownload_ids','redownload_missing_files','remove_history_ids','confirm_remove_history']},
  {t:'Storage', s:'where the history lives', adv:true, keys:['data_dir','history_db_path','use_google_drive','drive_dir','downloads_to_drive']},
  {t:'Folders', s:'how downloads are organised', adv:true, keys:['folder_template','folder_layout','auto_separate_forums']},
  {t:'Clone', s:'used when run_mode = clone', adv:true, keys:['clone_destination','clone_method','clone_add_tag','clone_keep_caption','clone_albums']},
  {t:'Media filters', s:'never applied to text', adv:true, keys:['extensions_input','name_regex','min_mib','max_mib']},
  {t:'Speed and safety', s:'the defaults are tuned — change only if you need to', adv:true, keys:['max_speed_mb','scan_limit','max_media_per_chat','parallel_downloads','chunk_workers','chunk_size_kb','pacing_ms','request_timeout_sec','lookup_timeout_sec','max_retries','max_flood_wait_minutes','album_probe_radius']},
  {t:'File names', s:'how saved files are called', adv:true, keys:['strip_chat_prefix','clean_tags']},
];
const LABELS = {
  links_input:['Links','chat or post links, separated by commas or new lines'],
  run_mode:['Run mode','download = save files · clone = copy to another chat'],
  scan_mode:['Scan mode','selected · media_only · messages_only · everything · info_only'],
  dl_text_messages:['Text messages','messages with no file'],
  include_captions:['Captions','the text attached to a photo, video or file'],
  text_format:['Text file format','messages.txt, messages.json or both'],
  dl_photos:['Photos',''], dl_videos:['Videos','includes round video messages'], dl_audio:['Audio',''],
  dl_voice_notes:['Voice notes',''], dl_documents:['Documents','PDFs and other files'],
  dl_animations:['GIFs',''], dl_stickers:['Stickers',''],
  target_topic_id:['Topic ID','0 = the whole chat'],
  target_topic_name:['Topic name','part of the topic title'],
  use_batches:['Use batches','plan files into batches with short codes'],
  batch_gb:['Batch size (GB)',''],
  session_limit_gb:['Session limit (GB)','new data per run · 0 = unlimited'],
  download_order:['Download order',''],
  show_ledger:['Show the ledger','one line per file with its status'],
  redownload_ids:['Redownload message IDs','e.g. 2250-2300 · clear it afterwards'],
  redownload_missing_files:['Redownload missing files','done in the history, but the file is gone'],
  remove_history_ids:['Forget history for IDs','destructive — makes them download again'],
  confirm_remove_history:['Confirm forgetting','needed before the line above does anything'],
  data_dir:['Data folder','history, zips and temporary files'],
  history_db_path:['History database','empty = inside the data folder'],
  use_google_drive:['Use Google Drive','Colab only'],
  drive_dir:['Drive folder','Colab only'],
  downloads_to_drive:['Download straight to Drive','Colab only'],
  folder_template:['Folder template','may use {username} and {channel_id} · empty = inside the data folder'],
  folder_layout:['Folder layout','by_type = photos/, videos/ … · single = one folder'],
  auto_separate_forums:['Separate forum topics','one folder per topic'],
  clone_destination:['Clone destination','me = Saved Messages, or @username / chat ID'],
  clone_method:['Clone method','reupload = send the files again · forward = keep the original'],
  clone_add_tag:['Add source tag','📁 chat / topic at the top of the caption'],
  clone_keep_caption:['Keep the caption',''],
  clone_albums:['Keep albums together',''],
  extensions_input:['Only these extensions','e.g. pdf, mp4'],
  name_regex:['Name matches regex',''],
  min_mib:['Minimum size (MiB)','0 = no minimum'], max_mib:['Maximum size (MiB)','0 = no maximum'],
  max_speed_mb:['Speed limit (MB/s)','0 = full speed, only Telegram pauses slow it down'],
  scan_limit:['Scan newest N messages','0 = all'],
  max_media_per_chat:['Max files per chat per run',''],
  parallel_downloads:['Files at once',''],
  chunk_workers:['Chunk workers per file',''],
  chunk_size_kb:['Chunk size (KB)','1024 is the most Telegram allows'],
  pacing_ms:['Request spacing (ms)',''],
  request_timeout_sec:['Request timeout (s)',''],
  lookup_timeout_sec:['Lookup timeout (s)',''],
  max_retries:['Max retries',''],
  max_flood_wait_minutes:['Max flood wait (min)','a longer Telegram pause stops the run'],
  album_probe_radius:['Album probe radius','how far to look for the other items of an album'],
  strip_chat_prefix:['Strip the chat prefix',''],
  clean_tags:['Remove [tags] from names',''],
  api_id:['api_id','from my.telegram.org'], api_hash:['api_hash','from my.telegram.org'],
  session_name:['Session file','tg_session, or a full path to an old .session file'],
  save_login_to_drive:['Save login to Drive','Colab only'],
};
// shown greyed in the two path boxes: what they become when left empty
const PLACEHOLDERS = {
  history_db_path: () => ((S.settings.data_dir || '') + '/tg_media_history.sqlite'),
  folder_template: () => ((S.settings.data_dir || '') + '/downloads/{username}_{channel_id}'),
};
const PARAM_FIELDS = {
  message_ids:{label:'Message IDs', ph:'2250-2300, 2310  —  or paste post links'},
  batches:{label:'Batches', ph:'3  ·  5-7  ·  C2-1'},
  files:{label:'File codes', ph:'C1-0147'},
  batches_per_run:{label:'How many batches', ph:'1', num:true},
  full_rescan:{label:'read the whole channel again (not only new posts)', check:true},
  plan_only:{label:'show the batches only (do not download)', check:true},
  pack_what:{label:'what to pack', sel:['downloaded batches','everything downloaded','ZIPs already made','my own path']},
  pack_batches:{label:'only these batches (empty = all)', ph:'3'},
  pack_send:{label:'send to', sel:['keep here','Google Drive','my PC (browser)']},
  repair_action:{label:'action', sel:['check','mark as NOT downloaded','mark as delivered','test ZIP files']},
  repair_batches:{label:'batches', ph:'3'},
  repair_confirm:{label:'confirm the change', check:true},
  redownload_confirm:{label:'yes — forget the history for these chats and download everything again', check:true},
};
let S = {}, current = ACTIONS[0], poll = null, lastEvent = 0, busy = false;
let filesState = {rows: [], sel: new Set()};

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s).replace(/[&<>]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
const fmtSize = (b) => { const u = ['B','KB','MB','GB','TB']; let v = b || 0, i = 0;
  while (v >= 1024 && i < u.length - 1){ v /= 1024; i++; } return (i ? v.toFixed(1) : v) + ' ' + u[i]; };

async function api(path, body){
  const r = await fetch(path, body === undefined ? {} : {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
  return r.json();
}

function showTab(name){
  const b = document.querySelector('nav button[data-tab=' + name + ']');
  if (!b) return;
  document.querySelectorAll('nav button').forEach(x => x.classList.remove('active'));
  document.querySelectorAll('section').forEach(x => x.classList.remove('active'));
  b.classList.add('active'); $('tab-' + name).classList.add('active');
}

function tabs(){
  document.querySelectorAll('nav button').forEach(b => b.onclick = () => {
    showTab(b.dataset.tab); location.hash = b.dataset.tab;
  });
  if (location.hash) showTab(location.hash.slice(1));
  window.onhashchange = () => { if (location.hash) showTab(location.hash.slice(1)); };
}

// ---------------- actions ----------------
function buildActions(){
  $('actions').innerHTML = ACTIONS.map((a,i) =>
    `<button class="act${a === current ? ' on' : ''}" data-i="${i}"><b>${a.label}</b><small>${a.hint}</small></button>`).join('');
  document.querySelectorAll('button.act').forEach(b => b.onclick = () => {
    current = ACTIONS[+b.dataset.i];
    document.querySelectorAll('button.act').forEach(x => x.classList.remove('on'));
    b.classList.add('on');
    buildParams();
    $('params').scrollIntoView({behavior: 'smooth', block: 'nearest'});
  });
  buildParams();
}

function topicRows(){
  return (S.topics && S.topics.length) ? S.topics : [];
}

function topicPicker(mode){
  const rows = topicRows();
  if (!rows.length){
    return `<p class="hint">Topic numbers are not loaded yet.
      <button class="tiny" onclick="runActionDirect('topics', {}, '📚 Show my topics')">📚 Load my topics</button></p>`;
  }
  if (mode === 'list'){
    return '<div class="picker">' + rows.map(t =>
      `<label class="prow"><input type="checkbox" class="tpick" data-topic="${t.num}" checked>
        <span class="num">${t.num}</span><span class="nm">${esc(t.label)}</span>
        <span class="meta">${t.total} files · ${t.left} left · ${t.size}</span></label>`).join('') +
      '</div><p class="hint">Untick the topics you do not want to see. Nothing ticked = all topics.</p>';
  }
  return '<div class="picker">' + rows.map(t =>
    `<div class="prow"><span class="num">${t.num}</span><span class="nm">${esc(t.label)}</span>
      <span class="meta">${t.left} left · ${t.total} files</span>
      <input type="number" min="0" class="tamount" data-topic="${t.num}" placeholder="how many"></div>`).join('') +
    '</div><p class="hint">Type how many files to take from a topic (oldest first). Leave it empty to skip that topic.</p>';
}

function buildParams(){
  const box = $('params');
  const title = `<b>${current.label}</b>`;
  if (!current.params.length){
    box.innerHTML = title + '<p class="hint">Nothing to fill in — press ▶ Run.</p>';
    return;
  }
  let body = '';
  if (current.params[0] === 'topic_pick') body = topicPicker('amount');
  else if (current.params[0] === 'topic_pick_have') body = topicPicker('amount');
  else if (current.params[0] === 'topic_pick_list') body = topicPicker('list');
  else body = '<div class="grid">' + current.params.map(p => {
    const f = PARAM_FIELDS[p] || {label:p};
    if (f.check) return `<label class="check"><input type="checkbox" id="p_${p}"><span>${f.label}</span></label>`;
    if (f.sel) return `<div><label>${f.label}</label><select id="p_${p}">${f.sel.map(o=>`<option>${o}</option>`).join('')}</select></div>`;
    return `<div><label>${f.label}</label><input id="p_${p}" ${f.num?'type="number"':''} placeholder="${f.ph||''}"></div>`;
  }).join('') + '</div>';
  box.innerHTML = title + body;
}

function collectParams(){
  const out = {};
  if (current.params[0] === 'topic_pick' || current.params[0] === 'topic_pick_have'){
    const parts = [];
    document.querySelectorAll('.tamount').forEach(el => {
      const n = parseInt(el.value, 10);
      if (n > 0) parts.push(el.dataset.topic + ':' + n);
    });
    out.topic_plan = parts.join(', ');
    if (current.id === 'have' && !out.topic_plan) out.topic_plan = '';
    return out;
  }
  if (current.params[0] === 'topic_pick_list'){
    const picked = [...document.querySelectorAll('.tpick')].filter(el => el.checked).map(el => el.dataset.topic);
    const all = document.querySelectorAll('.tpick').length;
    out.topic_plan = (picked.length === all) ? '' : picked.join(', ');
    return out;
  }
  (current.params || []).forEach(p => {
    const el = $('p_' + p); if (!el) return;
    if (el.type === 'checkbox') out[p] = el.checked;
    else if (el.value !== '') out[p] = el.type === 'number' ? Number(el.value) : el.value;
  });
  const pack = {}, rep = {};
  if (current.id === 'pack'){
    pack.what = out.pack_what || 'downloaded batches'; pack.batches = out.pack_batches || '';
    pack.send_to = out.pack_send || 'keep here';
  }
  if (current.id === 'repair'){
    rep.action = out.repair_action || 'check'; rep.batches = out.repair_batches || '';
    rep.confirm = !!out.repair_confirm; rep.zip_folder = S.settings.data_dir + '/zips';
  }
  if (current.id === 'pack'){ delete out.pack_what; delete out.pack_batches; delete out.pack_send; out.pack = pack; }
  if (current.id === 'repair'){ delete out.repair_action; delete out.repair_batches; delete out.repair_confirm; out.repair_opts = rep; }
  return out;
}

// ---------------- settings ----------------
function fieldHtml(k, v){
  const meta = LABELS[k] || [k, ''];
  const hint = meta[1] ? `<small>${esc(meta[1])}</small>` : `<small style="opacity:.45">${esc(k)}</small>`;
  const name = `<div class="name"><b>${esc(meta[0])}</b>${hint}</div>`;
  if (k === 'links_input')
    return `<div class="field wide"><div class="name"><b>${esc(meta[0])}</b><small>${esc(meta[1])}</small></div>
      <div class="ctl"><textarea id="s_${k}" placeholder="https://t.me/c/3765721254/2243">${esc(v)}</textarea></div></div>`;
  let ctl;
  if (typeof v === 'boolean')
    ctl = `<label class="switch"><input type="checkbox" id="s_${k}" ${v?'checked':''}><i></i></label>`;
  else if (SELECTS[k])
    ctl = `<select id="s_${k}">${SELECTS[k].map(o=>`<option ${String(o)===String(v)?'selected':''}>${o}</option>`).join('')}</select>`;
  else {
    const ph = PLACEHOLDERS[k] ? PLACEHOLDERS[k]() : '';
    ctl = `<input id="s_${k}" type="${typeof v === 'number' ? 'number' : 'text'}" value="${esc(v)}" placeholder="${esc(ph)}">`;
  }
  return `<div class="field" data-k="${k}" data-q="${esc((meta[0]+' '+k+' '+meta[1]).toLowerCase())}">${name}<div class="ctl">${ctl}</div></div>`;
}

function buildSettings(){
  const v = S.settings;
  $('settingsForm').innerHTML = GROUPS.map(g => {
    const fields = g.keys.filter(k => k in v).map(k => fieldHtml(k, v[k])).join('');
    if (g.adv)
      return `<details class="group adv"><summary><b>${esc(g.t)}</b><span class="sub">${esc(g.s || '')}</span></summary>
        <div class="fields">${fields}</div></details>`;
    return `<div class="group"><h3>${esc(g.t)}</h3><div class="sub">${esc(g.s || '')}</div>${fields}</div>`;
  }).join('');
  filterSettings();
}

function filterSettings(){
  const q = ($('sSearch').value || '').trim().toLowerCase();
  document.querySelectorAll('#settingsForm .group').forEach(g => {
    let shown = 0;
    g.querySelectorAll('.field').forEach(f => {
      const hit = !q || (f.dataset.q || '').includes(q);
      f.style.display = hit ? '' : 'none';
      if (hit) shown++;
    });
    g.style.display = shown ? '' : 'none';
    if (g.tagName === 'DETAILS' && q) g.open = shown > 0;   // open only what matches
  });
}

function readSettings(){
  const out = {};
  Object.keys(S.settings).forEach(k => {
    const el = $('s_' + k); if (!el) return;
    if (el.type === 'checkbox') out[k] = el.checked;
    else if (el.type === 'number') out[k] = el.value === '' ? 0 : Number(el.value);
    else out[k] = el.value;
  });
  return out;
}

async function saveSettings(){
  const r = await api('/api/settings', readSettings());
  S.settings = r.settings; $('saved').textContent = '✅ saved ' + new Date().toLocaleTimeString();
}

// ---------------- output ----------------
function log(html, cls){
  const el = $('log');
  const d = document.createElement('div'); if (cls) d.className = cls; d.innerHTML = html;
  el.appendChild(d); el.scrollTop = el.scrollHeight;
}

function closeBoard(){ $('board').innerHTML = ''; }

function drawBoard(ev){
  const files = (ev.files || []).map(f =>
    `<tr><td>${esc(f.name)}</td><td style="width:40%"><div class="bar"><i style="width:${f.pct}%"></i></div></td>
     <td>${f.pct}%</td><td>${f.paused ? '⏳ paused' : f.idle > 8 ? '💤 ' + f.idle + 's' : f.rate.toFixed(1) + ' MB/s'}</td></tr>`).join('');
  $('board').innerHTML = `<div class="boardbox"><div class="top"><b>${esc(ev.head)}</b>
    <span class="sp">⚡ ${ev.speed.toFixed(2)} MB/s</span><span>⏱ ${esc(ev.eta)} left</span>
    ${ev.pause ? '<span style="color:var(--warn)">⏳ Telegram pause ' + ev.pause + 's</span>' : ''}
    ${ev.pace ? '<span>limit ' + ev.pace + ' MB/s</span>' : ''}
    <button class="x" onclick="closeBoard()">✕</button></div>
    <div class="bar" style="margin-top:8px"><i style="width:${ev.pct}%"></i></div>
    <div style="color:var(--muted);font-size:12px">${ev.pct}% — ${fmtSize(ev.got)} of ${fmtSize(ev.total)}</div>
    <table class="mini">${files}</table></div>`;
}

function drawTable(ev){
  const rows = ev.rows.slice(0, 300).map(r => '<tr>' + r.map(c => `<td>${esc(c)}</td>`).join('') + '</tr>').join('');
  $('board').innerHTML = `<div class="boardbox"><div class="top"><b>${esc(ev.title)}</b>
    <button class="x" onclick="closeBoard()">✕</button></div>
    <table class="mini"><tr>${ev.header.map(h=>`<th>${esc(h)}</th>`).join('')}</tr>${rows}</table></div>`;
}

function drawBatches(ev){
  const rows = (ev.rows || []).map(b => `<tr>
      <td><b>${esc(b.label)}</b></td><td>${esc(b.state)}</td><td>${b.files}</td><td>${esc(b.size)}</td>
      <td>${esc(b.delivered)}</td><td>${esc(b.title)}</td>
      <td><button class="tiny" onclick="runActionDirect('batches', {batches:'${b.num}-${b.batch}'}, '🗂️ Download ${b.label}')">⬇️ Download</button></td>
    </tr>`).join('');
  $('board').innerHTML = `<div class="boardbox"><div class="top"><b>🗂️ Batches (${(ev.rows || []).length})</b>
      <button class="x" onclick="closeBoard()">✕</button></div>
    <div class="flwrap"><table class="mini">
      <tr><th>Batch</th><th>State</th><th>Files</th><th>Size</th><th>Delivered</th><th>Chat</th><th></th></tr>
      ${rows}</table></div>
    <p class="hint">Press ⬇️ Download to fetch one batch now. index.csv lists every code.</p></div>`;
}

// ---------------- the file list: filters + selection ----------------
function drawFiles(ev){
  filesState = {rows: ev.rows || [], sel: new Set(), limit: PAGE_ROWS};
  const kinds = [...new Set(filesState.rows.map(r => r.kind))];
  const topics = [...new Map(filesState.rows.map(r => [r.num, r.topic])).entries()];
  $('board').innerHTML = `<div class="boardbox">
    <div class="top"><b>📋 Files (${filesState.rows.length})</b>
      <button class="x" onclick="closeBoard()">✕</button></div>
    <div class="flbar">
      <select id="flTopic"><option value="">All topics</option>
        ${topics.map(([n,t]) => `<option value="${n}">${n}. ${esc(t)}</option>`).join('')}</select>
      <select id="flKind"><option value="">All types</option>
        ${kinds.map(k => `<option value="${k}">${k}</option>`).join('')}</select>
      <input id="flSearch" placeholder="search name…">
      <button class="tiny" id="flAll">Select all shown</button>
      <button class="tiny" id="flNone">Clear</button>
      <span class="hint" style="margin:0">range:</span>
      <input id="flFrom" type="number" min="1" placeholder="from">
      <input id="flTo" type="number" min="1" placeholder="to">
      <button class="tiny" id="flRange">Select range</button>
    </div>
    <div class="flwrap"><table class="mini" id="flTable">
      <tr><th class="pickcell"></th><th>#</th><th>Topic</th><th>Type</th><th>File</th><th>Size</th><th>State</th></tr>
    </table></div>
    <div class="row"><button class="primary" id="flGo" disabled>⬇️ Download selected (0)</button>
      <label class="check" style="margin:0"><input type="checkbox" id="flForce"><span>also re-download files marked ✅ done</span></label>
      <span class="hint" id="flHint">Tick files, then press Download selected.</span></div>
  </div>`;
  $('flTopic').onchange = $('flKind').onchange = () => { filesState.limit = PAGE_ROWS; renderFiles(); };
  $('flSearch').oninput = () => { filesState.limit = PAGE_ROWS; renderFiles(); };
  $('flAll').onclick = () => { visibleFiles().forEach(r => filesState.sel.add(r.msg_id)); renderFiles(); };  // every filtered row
  $('flNone').onclick = () => { filesState.sel.clear(); renderFiles(); };
  $('flRange').onclick = () => {
    const vis = visibleFiles();
    const a = parseInt($('flFrom').value, 10), b = parseInt($('flTo').value, 10);
    if (!a) return;
    vis.slice(a - 1, (b || a)).forEach(r => filesState.sel.add(r.msg_id));
    renderFiles();
  };
  $('flGo').onclick = () => {
    const ids = [...filesState.sel].sort((x, y) => x - y);
    if (!ids.length) return;
    runActionDirect('ids', {message_ids: compactRanges(ids), force: $('flForce').checked},
                    '⬇️ Download ' + ids.length + ' selected file(s)');
  };
  renderFiles();
}

function visibleFiles(){
  const t = $('flTopic').value, k = $('flKind').value, q = ($('flSearch').value || '').toLowerCase();
  return filesState.rows.filter(r =>
    (!t || String(r.num) === t) && (!k || r.kind === k) && (!q || r.name.toLowerCase().includes(q)));
}

const PAGE_ROWS = 250;      // rows drawn at once; "Show more" adds another page

function renderFiles(){
  const all = visibleFiles();
  const rows = all.slice(0, filesState.limit);
  const table = $('flTable');
  table.innerHTML = '<tr><th class="pickcell"></th><th>#</th><th>Topic</th><th>Type</th><th>File</th><th>Size</th><th>State</th></tr>' +
    rows.map(r => `<tr class="${filesState.sel.has(r.msg_id) ? 'sel' : ''}">
      <td class="pickcell"><input type="checkbox" class="fchk" data-id="${r.msg_id}" ${filesState.sel.has(r.msg_id) ? 'checked' : ''}></td>
      <td>${r.pos}</td><td>${r.num}. ${esc(r.topic)}</td><td>${esc(r.kind)}</td>
      <td>${esc(r.name)}</td><td>${r.size_text}</td><td>${r.done ? '✅ done' : '⬜ new'}</td></tr>`).join('');
  if (all.length > rows.length)
    table.innerHTML += `<tr><td colspan="7"><button class="tiny" id="flMore">Show more… (${rows.length} of ${all.length} shown)</button></td></tr>`;
  table.querySelectorAll('.fchk').forEach(c => c.onchange = () => {
    const id = Number(c.dataset.id);
    c.checked ? filesState.sel.add(id) : filesState.sel.delete(id);
    renderFiles();
  });
  const more = $('flMore');
  if (more) more.onclick = () => { filesState.limit += PAGE_ROWS; renderFiles(); };
  $('flGo').disabled = filesState.sel.size === 0;
  $('flGo').textContent = '⬇️ Download selected (' + filesState.sel.size + ')';
  $('flHint').textContent = all.length + ' match · showing ' + rows.length + ' · ' + filesState.sel.size + ' selected';
}

function compactRanges(ids){
  const parts = [];
  let start = ids[0], prev = ids[0];
  for (let i = 1; i <= ids.length; i++){
    const cur = ids[i];
    if (cur === prev + 1){ prev = cur; continue; }
    parts.push(start === prev ? String(start) : start + '-' + prev);
    start = prev = cur;
  }
  return parts.join(', ');
}

async function pollEvents(){
  if (!busy) return;
  try {
    const r = await api('/api/events?since=' + lastEvent);
    (r.events || []).forEach(ev => {
      lastEvent = ev.i + 1;
      if (ev.kind === 'say') log(esc(ev.text));
      else if (ev.kind === 'line') log(esc(ev.text), 'dim');
      else if (ev.kind === 'board') drawBoard(ev);
      else if (ev.kind === 'table') drawTable(ev);
      else if (ev.kind === 'topics') { S.topics = ev.rows; buildParams(); }
      else if (ev.kind === 'files') drawFiles(ev);
      else if (ev.kind === 'batches') drawBatches(ev);
      else if (ev.kind === 'error') log(esc(ev.text), 'err');
      else if (ev.kind === 'done'){
        log('✅ finished — ' + ev.saved + ' file(s)', 'ok');
        (ev.folders || []).forEach(f => log('📁 ' + esc(f), 'dim'));
      }
    });
    if (!r.running){ busy = false; setBusy(false); }
  } catch (e) { /* keep polling */ }
  if (busy) poll = setTimeout(pollEvents, 700);
}

function setBusy(on){
  $('run').disabled = on; $('stop').disabled = !on;
  $('runhint').textContent = on ? 'working… (see the Output tab)' : '';
}

async function runActionDirect(actionId, params, label){
  if (busy) return;
  const r = await api('/api/action', {action: actionId, params: params || {}});
  if (r.error){ log(esc(r.error), 'err'); return; }
  busy = true; lastEvent = 0; setBusy(true); $('log').innerHTML = '';
  log('<b>▶ ' + esc(label) + '</b>', 'dim');
  poll = setTimeout(pollEvents, 300);
}

async function runAction(){
  if (busy) return;
  await saveSettings();
  const params = collectParams();
  if (current.id === 'redownload_all' && !params.redownload_confirm){
    alert('Tick the box first — this forgets the history for these chats.');
    return;
  }
  if (current.id === 'redownload_all') delete params.redownload_confirm;
  runActionDirect(current.id, params, current.label);
}

let loginSent = false;
function setLoginSent(on, text){
  loginSent = on; $('doLogin').disabled = !on;
  if (text !== undefined) $('loginHint').textContent = text;
}

async function refreshWho(){
  try {
    const r = await api('/api/status');
    const el = $('who');
    if (r.authorized){ el.textContent = '✅ ' + r.name; el.classList.add('on'); }
    else { el.textContent = 'not logged in'; el.classList.remove('on'); }
  } catch(e){}
}

async function boot(){
  S = await api('/api/state');
  S.topics = S.topics || [];
  $('build').textContent = 'Telegram Media Tool ' + S.build;
  tabs(); buildActions(); buildSettings(); refreshWho();
  $('save').onclick = saveSettings;
  $('sSearch').oninput = filterSettings;
  // moving the data folder carries the paths that lived inside the old one
  const dataDirBox = $('s_data_dir');
  if (dataDirBox) dataDirBox.onchange = () => {
    const oldDir = S.settings.data_dir || '', newDir = dataDirBox.value.trim();
    if (!oldDir || !newDir || newDir === oldDir) return;
    ['s_folder_template', 's_history_db_path'].forEach(id => {
      const el = $(id); if (!el) return;
      if (el.value.startsWith(oldDir)) el.value = newDir + el.value.slice(oldDir.length);
      if (!el.value) el.placeholder = PLACEHOLDERS[id.slice(2)]();
    });
    $('saved').textContent = '📁 data folder changed — the two paths above were moved too (press Save)';
  };
  $('run').onclick = runAction;
  $('stop').onclick = async () => {
    await api('/api/cancel', {});
    log('🛑 stopping…', 'dim');
    setTimeout(async () => { const st = await api('/api/events?since=' + lastEvent);
      if (!st.running){ busy = false; setBusy(false); } }, 1500);
  };
  $('clearLog').onclick = () => { $('log').innerHTML = ''; };
  $('updateApp').onclick = async () => {
    const b = $('updateApp'); b.disabled = true; b.textContent = '⟳ checking…';
    const r = await api('/api/update', {});
    b.disabled = false; b.textContent = '⟳ Update';
    alert(r.ok ? (r.message || 'done') : ('❌ ' + (r.error || 'update failed')));
    if (r.updated) $('build').textContent = 'Telegram Media Tool ' + (r.to || '') + ' — restart the tool to use it';
  };
  $('stopServer').onclick = async () => {
    if (!confirm('Stop the web server? This page will stop working.')) return;
    await api('/api/shutdown', {});
    document.body.innerHTML = '<div style="padding:40px;font:15px sans-serif;color:#e7eaf0">' +
      '⏻ Server stopped. You can close this tab.</div>';
  };
  $('loginSession').onclick = async () => {
    $('sessionHint').textContent = '🔓 opening the session file…';
    const r = await api('/api/login/session', {api_id: Number($('lg_api_id').value), api_hash: $('lg_api_hash').value,
                                               session_name: $('lg_session').value.trim(),
                                               history_db_path: $('lg_db').value.trim()});
    $('sessionHint').textContent = r.error ? '❌ ' + r.error : '✅ logged in as ' + r.name + ' — using ' + r.session;
    if (!r.error) S.settings = (await api('/api/state')).settings;
    refreshWho();
  };
  $('sendCode').onclick = async () => {
    $('loginHint').textContent = '📨 asking Telegram…';
    const r = await api('/api/login', {api_id: Number($('lg_api_id').value), api_hash: $('lg_api_hash').value,
                                       session_name: $('lg_session').value.trim() || S.settings.session_name,
                                       history_db_path: $('lg_db').value.trim(), phone: $('lg_phone').value});
    if (r.error){ $('loginHint').textContent = '❌ ' + r.error; return; }
    if (r.already){ setLoginSent(false, '✅ already logged in as ' + r.name); refreshWho(); return; }
    setLoginSent(true, '📨 code sent to ' + r.phone + ' — type it below');
    refreshWho();
  };
  $('doLogin').onclick = async () => {
    const r = await api('/api/login/code', {code: $('lg_code').value, password: $('lg_pass').value});
    if (r.error){ $('loginHint').textContent = '❌ ' + r.error; return; }
    if (r.needs_password){ $('loginHint').textContent = '🔑 this account has a two-step password — type it and press Log in again'; return; }
    setLoginSent(false, '✅ logged in as ' + r.name);
    $('lg_code').value = ''; $('lg_pass').value = '';
    refreshWho();
  };
  $('lg_api_id').value = S.settings.api_id || '';
  $('lg_api_hash').value = S.settings.api_hash || '';
  const sess = S.settings.session_name || '';
  if (sess.includes('/') || sess.includes('\\') || sess.endsWith('.session')) $('lg_session').value = sess;
  else if (sess) $('lg_session').placeholder = 'current: ' + sess + ' — type a full path to use another file';
  $('lg_db').placeholder = S.settings.history_db_path || '/home/you/Downloads/tg_media_history.sqlite';
  if (S.pending && S.pending.sent) setLoginSent(true, '📨 code already sent to ' + S.pending.phone + ' — type it below');
  setInterval(refreshWho, 20000);
}
boot();
</script>
</body></html>
"""
