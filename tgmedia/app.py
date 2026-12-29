"""The orchestration layer: what each button/command actually runs.

Every UI (console, web page, Colab notebook) calls ``run_action`` — one place
to add a new command for all three.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from . import runtime, speedtest
from .batches import run_batches
from .clone import run_clone
from .engine import run_download
from .flood import FloodGate, StopSession
from .history import backup_history, open_history, summary_line
from .pack import deliver
from .repair import repair
from .scanner import run_info
from .settings import build_config, tweak
from .study import study
from .util import clear_notices, say

#: UI action name → what it does (see run_action).
ACTIONS = (
    "info",
    "download",
    "clone",
    "batches",
    "refresh",
    "topics",
    "list",
    "download_topic",
    "ids",
    "have",
    "pack",
    "repair",
    "speedtest",
    "redownload_all",
)


async def main(cfg, batches="", files="", force=False, plan_only=False, batches_per_run=1,
               forget_all=False):
    """Validate settings, open the history, run the chosen mode, and always close safely."""
    await runtime.cancel_running()
    clear_notices()
    plan = (["text messages"] if cfg.text else []) + (["captions"] if cfg.captions else []) + sorted(cfg.kinds)
    print(f"▶️ {cfg.run_mode} | mode {cfg.scan_mode} | saving: {', '.join(plan)}")
    if (str(batches).strip() or str(files).strip() or plan_only) and (cfg.run_mode != "download" or not cfg.use_batches):
        raise ValueError("⚙️ batches / files / plan_only need run_mode=download and use_batches ticked.")
    client = runtime.require_client()
    if not client.is_connected():
        await client.connect()
    db = open_history(cfg)
    say(summary_line(db))
    try:
        gate = FloodGate(cfg.pacing_sec, cfg.max_flood_wait, db)
        if cfg.scan_mode == "info_only":
            await run_info(cfg, gate)
            return []
        if cfg.run_mode == "clone":
            return await run_clone(cfg, gate, db)
        if cfg.use_batches:
            return await run_batches(cfg, gate, db, batches, files, force, plan_only, batches_per_run,
                                     forget_all=forget_all)
        return await run_download(cfg, gate, db, forget_all=forget_all)
    except StopSession as stop:
        print(f"\n🛑 Session stopped safely.\n{stop}")
        return []
    except asyncio.CancelledError:
        print("\n🛑 Stopped by you. Finished files and partial progress are saved; run again to continue.")
        raise
    finally:
        backup_history(db, cfg)
        db.close()


async def speed_check(cfg):
    """A single short speed check (a few MB, one connection) — never a throttle."""
    await runtime.cancel_running()
    clear_notices()
    client = runtime.require_client()
    if not client.is_connected():
        await client.connect()
    db = open_history(cfg)
    try:
        gate = FloodGate(cfg.pacing_sec, cfg.max_flood_wait, db)
        return await speedtest.check_speed(cfg, gate, db, say)
    finally:
        db.close()


async def run_action(
    cfg,
    action: str,
    *,
    topic_plan: str = "",
    message_ids: str = "",
    subjects: str = "",
    force: bool = False,
    batches: str = "",
    files: str = "",
    batches_per_run: int = 1,
    plan_only: bool = False,
    pack: dict | None = None,
    repair_opts: dict | None = None,
):
    """Run one named action. Returns {"action", "saved", "message"}.

    The saved channel list is the default source: only the "refresh" action reads the
    channel again, and the setting is reset afterwards so the next action is offline
    again (reading Telegram over and over is what gets an account rate-limited).
    """
    if action != "refresh":
        runtime.REFRESH["mode"] = "saved"
    try:
        result = await _run_action(cfg, action, topic_plan, message_ids, subjects, force, batches, files,
                                   batches_per_run, plan_only, pack, repair_opts)
        result["folders"] = sorted({str(Path(p).parent) for p in (result.get("saved") or [])})
        return result
    finally:
        runtime.REFRESH["mode"] = "saved"


async def _run_action(cfg, action, topic_plan, message_ids, subjects, force, batches, files, batches_per_run,
                      plan_only, pack, repair_opts):
    """The body of run_action (one action, one branch)."""
    if action == "info":
        return {"action": action, "saved": await main(tweak(cfg, scan_mode="info_only"))}
    if action == "download":
        return {"action": action, "saved": await main(tweak(cfg, run_mode="download", use_batches=False))}
    if action == "clone":
        return {"action": action, "saved": await main(tweak(cfg, run_mode="clone"))}
    if action == "batches":
        return {
            "action": action,
            "saved": await main(cfg, batches, files, force, plan_only, batches_per_run),
        }
    if action in ("refresh", "topics", "list", "download_topic", "ids", "have"):
        study_action = {"download_topic": "download"}.get(action, action)
        return {
            "action": action,
            "saved": await study(cfg, study_action, topic_plan, message_ids, subjects, force),
        }
    if action == "pack":
        opts = dict(pack or {})
        return {"action": action, "saved": deliver(cfg, **opts)}
    if action == "repair":
        opts = dict(repair_opts or {})
        repair(cfg, **opts)
        return {"action": action, "saved": []}
    if action == "redownload_all":
        return {"action": action, "saved": await main(cfg, forget_all=True)}
    if action == "speedtest":
        return {"action": action, "saved": [], "speed": await speed_check(cfg)}
    raise ValueError(f"Unknown action {action!r}. Known: {', '.join(ACTIONS)}")


def config_from(values: dict, require_links: bool = True):
    """``settings.build_config`` with the friendly errors kept in one place."""
    return build_config(values, require_links=require_links)
