"""Command-line interface: ``python run.py <command>``.

Thin layer only — it reads the settings file, applies the flags, picks the
console UI and calls ``app.run_action``.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from . import BUILD, version_line
from . import settings as settings_mod

#: commands that work offline (they never talk to Telegram)
LOCAL_COMMANDS = ("pack", "repair", "db", "update")

# (flag, settings key, kind)  — convenience shortcuts for the most-used settings
OVERRIDES = [
    ("--links", "links_input", str),
    ("--run-mode", "run_mode", str),
    ("--scan-mode", "scan_mode", str),
    ("--topic-id", "target_topic_id", int),
    ("--topic-name", "target_topic_name", str),
    ("--no-batches", "use_batches", "false"),
    ("--batch-gb", "batch_gb", float),
    ("--max-speed-mb", "max_speed_mb", float),
    ("--parallel", "parallel_downloads", int),
    ("--chunk-size-kb", "chunk_size_kb", int),
    ("--chunk-workers", "chunk_workers", int),
    ("--session-limit-gb", "session_limit_gb", float),
    ("--data-dir", "data_dir", str),
    ("--drive", "use_google_drive", "true"),
]


def _dest(flag: str) -> str:
    """argparse name for a flag: --max-speed-mb -> max_speed_mb."""
    return flag[2:].replace("-", "_")


def _add_set_flag(p):
    """Every command can change any setting for this run: --set key=value."""
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="change any setting for this run")


def _add_overrides(p):
    _add_set_flag(p)
    for flag, _key, kind in OVERRIDES:
        if kind in ("false", "true"):
            p.add_argument(flag, dest=_dest(flag), action="store_true", default=None)
        else:
            p.add_argument(flag, dest=_dest(flag), type=kind, default=None)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="run.py",
        description="Telegram Media Tool — download, archive or clone messages from chats you can access.",
    )
    p.add_argument("--settings", default=settings_mod.SETTINGS_FILE, help="settings file (default: %(default)s)")
    p.add_argument("--version", action="store_true", help="print the build and exit")
    p.add_argument("--debug", action="store_true", help="also show the debug log on the terminal (it is always written to tgmedia.log)")
    sub = p.add_subparsers(dest="command")

    login = sub.add_parser("login", help="log in — with an existing .session file, or with your phone")
    login.add_argument("--api-id", type=int, default=None)
    login.add_argument("--api-hash", default=None)
    login.add_argument("--session", default="", metavar="FILE",
                       help="path to an existing .session file (no phone or code needed)")
    login.add_argument("--db", default="", metavar="FILE", help="path to your tg_media_history.sqlite")
    login.add_argument("--phone", default=None)

    sub.add_parser("status", help="who is logged in")
    sub.add_parser("db", help="what your history database holds (no login needed)")
    up = sub.add_parser("update", help="download the newest version of this tool from GitHub")
    up.add_argument("--check", action="store_true", help="only say whether an update exists")

    st = sub.add_parser("settings", help="show or change the settings file")
    st.add_argument("--show", action="store_true")
    st.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
    st.add_argument("--reset", action="store_true")

    sub.add_parser("info", help="count what the links hold (saves nothing)")
    sub.add_parser("speedtest", help="one short speed check: is it Telegram or your network?")
    sub.add_parser("download", help="download with the current settings")
    sub.add_parser("clone", help="clone to another chat")
    sub.add_parser("redownload", help="forget the history for these chats and fetch every file again")

    b = sub.add_parser("batches", help="batch actions (codes, next batch)")
    b.add_argument("--show", action="store_true", help="list the batches only")
    b.add_argument("--batch", default="", help="e.g. 3 or 5-7 or C2-1")
    b.add_argument("--file", default="", help="e.g. C1-0147")
    b.add_argument("--per-run", type=int, default=1, help="how many batches to download")
    b.add_argument("--force", action="store_true")

    r = sub.add_parser("refresh", help="read the channel again for new posts")
    r.add_argument("--full", action="store_true", help="read the whole channel again, not just new posts")

    sub.add_parser("topics", help="numbered topic table")

    li = sub.add_parser("list", help="list files in topics")
    li.add_argument("--plan", default="", help='e.g. "1:10, 2:10" or "1,2" (empty = all)')

    g = sub.add_parser("get", help="download by topic plan")
    g.add_argument("--plan", default="", help='e.g. "1:10, 2:10, 3:14, 4:9" or "2:11-20" or "2:all"')
    g.add_argument("--subjects", default="", help='only for channels without topics: "English=english; Maths=math"')

    i = sub.add_parser("ids", help="download by message ID (or post links)")
    i.add_argument("--ids", default="", help='e.g. "2250-2300, 2310"')
    i.add_argument("--force", action="store_true", help="download them again even if done")
    i.add_argument("--subjects", default="")

    h = sub.add_parser("have", help="mark files as already downloaded")
    h.add_argument("--plan", default="", help='e.g. "1:1-12"')

    pk = sub.add_parser("pack", help="ZIP finished batches and send them")
    pk.add_argument("--what", default="downloaded batches",
                    choices=["downloaded batches", "everything downloaded", "ZIPs already made", "my own path"])
    pk.add_argument("--batch", default="", help="only these batches, e.g. 3")
    pk.add_argument("--own-path", default="")
    pk.add_argument("--no-zip", action="store_true", help="copy the files as they are")
    pk.add_argument("--send-to", default="keep here",
                    choices=["keep here", "Google Drive", "my PC (browser)"])
    pk.add_argument("--drive-folder", default="/content/drive/MyDrive/TelegramMediaTool/zips")
    pk.add_argument("--include-messages", action="store_true", help="put messages.txt/json in the ZIP")
    pk.add_argument("--delete-originals", action="store_true")
    pk.add_argument("--delete-zip-after", action="store_true")
    pk.add_argument("--new-drive-account", action="store_true")

    rp = sub.add_parser("repair", help="check the history, mark batches, test ZIPs")
    rp.add_argument("--action", default="check",
                    choices=["check", "mark as NOT downloaded", "mark as delivered", "test ZIP files"])
    rp.add_argument("--batch", default="")
    rp.add_argument("--file", default="")
    rp.add_argument("--zip-folder", default="")
    rp.add_argument("--confirm", action="store_true")

    sv = sub.add_parser("serve", help="start the web page (default port 8080)")
    sv.add_argument("--port", type=int, default=8080)
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--no-browser", action="store_true")

    for name in ("info", "download", "clone", "redownload", "batches", "refresh", "topics", "list", "get", "ids",
                 "have", "pack", "repair", "speedtest"):
        _add_overrides(sub.choices[name])
    for name in ("login", "status", "db", "update"):
        _add_set_flag(sub.choices[name])     # these need only --set, not the download flags
    return p


def apply_overrides(values: dict, args) -> dict:
    """Flags and --set KEY=VALUE on top of the settings file."""
    before = str(values.get("data_dir") or "")
    for flag, key, kind in OVERRIDES:
        value = getattr(args, _dest(flag), None)
        if value is None:
            continue
        values[key] = (not value) if kind == "false" else True if kind == "true" else value
    for item in getattr(args, "set", []) or []:
        key, _, raw = str(item).partition("=")
        key = key.strip()
        if key not in values:
            raise SystemExit(f"Unknown setting: {key}")
        values[key] = _typed(raw, values[key])
    _follow_data_dir(values, before)
    return values


def _follow_data_dir(values: dict, before: str):
    """When data_dir moves, the paths that were inside the old folder move with it."""
    after = str(values.get("data_dir") or "")
    if not before or not after or after == before:
        return
    for key in ("folder_template", "history_db_path"):
        current = str(values.get(key) or "")
        if current.startswith(before):
            values[key] = after + current[len(before):]


def _typed(raw: str, current):
    """'3' for an int setting stays an int; 'true'/'false' for a bool stays a bool."""
    if isinstance(current, bool):
        return str(raw).strip().lower() in ("1", "true", "yes", "on")
    if isinstance(current, int):
        return int(raw)
    if isinstance(current, float):
        return float(raw)
    return raw


async def _dispatch(args, values) -> int:
    from . import app, runtime, session
    from . import settings as sm
    from .progress import set_sink
    from .ui.console import CliSink

    set_sink(CliSink())
    cmd = args.command

    if cmd == "status":
        api = sm.normalize(values)
        try:
            await session.connect(api["api_id"], api["api_hash"], api["session_name"])
        except (PermissionError, ValueError) as exc:
            print(f"🔐 {exc}")
            return 1
        me = await session.status()
        print(f"✅ Logged in as {me['name']}")
        return 0

    if cmd == "refresh":
        runtime.REFRESH["mode"] = "full" if args.full else "new"
    elif cmd != "serve":
        runtime.REFRESH["mode"] = "saved"

    if cmd in ("settings",):
        if args.reset:
            values = sm.defaults()
        for item in args.set or []:
            key, _, raw = str(item).partition("=")
            if key.strip() not in values:
                raise SystemExit(f"Unknown setting: {key}")
            values[key] = _typed(raw, values[key.strip()])
        sm.save(values, args.settings)
        print(json.dumps(values, indent=2, ensure_ascii=False))
        return 0

    if cmd == "login":
        api = sm.normalize(values)
        api_id = args.api_id or api["api_id"]
        api_hash = args.api_hash or api["api_hash"]
        if args.session:
            values["session_name"] = args.session
        if args.db:
            values["history_db_path"] = args.db
        values["api_id"], values["api_hash"] = int(api_id), str(api_hash)
        sm.save(values, args.settings)
        try:
            if args.session:  # an existing .session file: only api_id + api_hash are needed
                result = await session.login_with_session(api_id, api_hash, args.session)
                print(f"✅ Logged in with {result['session']} as {result['name']}")
            else:
                result = await session.login_interactive(api_id, api_hash, values["session_name"], args.phone)
                print(f"✅ Already logged in as {result['name']} — nothing to do." if result.get("already")
                      else f"✅ Logged in as {result['name']}")
        except (ValueError, RuntimeError) as exc:
            print(f"❌ {exc}")
            return 1
        except (ConnectionError, TimeoutError, OSError) as exc:
            print(f"❌ Could not reach Telegram: {type(exc).__name__}: {exc}")
            return 1
        if args.db:
            print(f"📄 History database: {args.db}")
        return 0

    if cmd == "update":
        from . import update as update_mod

        report = update_mod.update(check_only=args.check)
        print(("✅ " if report.get("ok") else "❌ ") + (report.get("message") or report.get("error", "")))
        return 0 if report.get("ok") else 1

    if cmd == "db":
        from . import history as history_mod

        cfg = sm.build_config(values, require_links=False)
        print(f"⚙️ Settings: {args.settings}")
        print(f"📄 History path: {cfg.history_db}"
              + ("" if cfg.history_db.exists() else "   ⚠️ does not exist yet"))
        print(f"📁 Downloads: {cfg.folder_template}")
        db = history_mod.open_history(cfg)
        try:
            for line in history_mod.describe(db):
                print(line)
        finally:
            db.close()
        return 0

    if cmd == "serve":
        from .ui.web import serve

        serve(args.settings, host=args.host, port=args.port, open_browser=not args.no_browser)
        return 0

    # pack and repair only read local files and the history database: no login needed
    if cmd not in LOCAL_COMMANDS:
        api = sm.normalize(values)
        try:
            await session.connect(api["api_id"], api["api_hash"], api["session_name"])
        except (PermissionError, ValueError) as exc:
            print(f"🔐 {exc}")
            return 1

    cfg = sm.build_config(values, require_links=cmd not in ("pack", "repair"))
    params = {}
    if cmd == "download":
        result = await app.run_action(cfg, "download")
    elif cmd == "info":
        result = await app.run_action(cfg, "info")
    elif cmd == "redownload":
        result = await app.run_action(cfg, "redownload_all")
    elif cmd == "speedtest":
        result = await app.run_action(cfg, "speedtest")
    elif cmd == "clone":
        result = await app.run_action(cfg, "clone")
    elif cmd == "batches":
        result = await app.run_action(
            cfg, "batches", batches=args.batch, files=args.file, plan_only=args.show, force=args.force,
            batches_per_run=args.per_run,
        )
    elif cmd == "topics":
        result = await app.run_action(cfg, "topics")
    elif cmd == "list":
        result = await app.run_action(cfg, "list", topic_plan=args.plan)
    elif cmd == "get":
        result = await app.run_action(cfg, "download_topic", topic_plan=args.plan, subjects=args.subjects)
    elif cmd == "ids":
        result = await app.run_action(cfg, "ids", message_ids=args.ids, force=args.force, subjects=args.subjects)
    elif cmd == "have":
        result = await app.run_action(cfg, "have", topic_plan=args.plan)
    elif cmd == "pack":
        result = await app.run_action(
            cfg, "pack",
            pack=dict(
                what=args.what, batches=args.batch, own_path=args.own_path, make_a_zip=not args.no_zip,
                send_to=args.send_to, drive_folder=args.drive_folder, new_drive_account=args.new_drive_account,
                delete_originals=args.delete_originals, delete_zip_after=args.delete_zip_after,
                include_messages=args.include_messages,
            ),
        )
    elif cmd == "repair":
        result = await app.run_action(
            cfg, "repair",
            repair_opts=dict(action=args.action, batches=args.batch, files=args.file,
                             zip_folder=args.zip_folder or str(cfg.zip_dir), confirm=args.confirm),
        )
    else:  # refresh falls through to study("refresh")
        result = await app.run_action(cfg, "refresh")
    print(f"\n✅ {cmd} finished · {len(result.get('saved') or [])} file(s)")
    for folder in result.get("folders") or []:
        print(f"   📁 {folder}")
    return 0


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.version:
        print(version_line())
        return 0
    if not args.command:
        print(version_line())
        parser.print_help()
        return 0
    values = settings_mod.load(args.settings)
    values = apply_overrides(values, args)
    from .logs import configure

    configure(Path(str(values.get("data_dir") or ".")) / "tgmedia.log",
              level="DEBUG" if args.debug else None)
    try:
        return asyncio.run(_dispatch(args, values))
    except KeyboardInterrupt:
        print("\n🛑 Stopped by you. Finished files and partial progress are saved.")
        return 130
    except ValueError as exc:
        print(f"❌ {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
