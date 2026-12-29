"""Settings and validation — no Telethon, no UI.

Everything the tool can be told lives in one plain dict (JSON-friendly), with
the same key names the old Colab form used.  ``build_config`` checks the values
and returns a frozen ``Cfg`` that the rest of the code reads.

    from tgmedia import settings
    s = settings.load()                  # tgmedia_settings.json next to you
    s["links_input"] = "https://t.me/c/123/45"
    cfg = settings.build_config(s)       # raises ValueError with a friendly text
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, replace
from pathlib import Path

KIND_FOLDERS = {
    "photo": "photos",
    "video": "videos",
    "audio": "audio",
    "voice": "voice_notes",
    "document": "documents",
    "animation": "animations",
    "sticker": "stickers",
}
ALL_KINDS = frozenset(KIND_FOLDERS)
GB = 1_073_741_824
CHUNK_SIZES_KB = (64, 128, 256, 512, 1024)  # 1024 = the most Telegram allows per request

SETTINGS_FILE = "tgmedia_settings.json"


def data_dir() -> Path:
    """Where history, downloads and ZIPs go by default (override with TGMEDIA_HOME)."""
    return Path(os.environ.get("TGMEDIA_HOME") or (Path.home() / "TelegramMediaTool"))


def defaults() -> dict:
    """Every setting, with the value a new user should start from."""
    base = data_dir()
    return {
        # --- account (never sent anywhere) ---
        "api_id": 0,
        "api_hash": "",
        "session_name": "tg_session",
        "save_login_to_drive": False,
        # --- source ---
        "links_input": "",
        # --- mode ---
        "run_mode": "download",
        "scan_mode": "selected",
        # --- what to save ---
        "dl_text_messages": True,
        "include_captions": True,
        "text_format": "both",
        "dl_photos": True,
        "dl_videos": True,
        "dl_audio": True,
        "dl_voice_notes": True,
        "dl_documents": True,
        "dl_animations": True,
        "dl_stickers": True,
        # --- topic ---
        "target_topic_id": 0,
        "target_topic_name": "",
        # --- batches ---
        "use_batches": True,
        "batch_gb": 10.0,
        # --- without batches ---
        "session_limit_gb": 15.0,
        "download_order": "oldest_first",
        "show_ledger": True,
        "redownload_ids": "",
        "redownload_missing_files": False,
        "remove_history_ids": "",
        "confirm_remove_history": False,
        # --- storage ---
        # data_dir is the one folder to change: an empty path below means "inside it"
        "data_dir": str(base),
        "history_db_path": "",
        "use_google_drive": False,
        "drive_dir": "/content/drive/MyDrive/TelegramMediaTool",
        "downloads_to_drive": False,
        # --- folders ---
        "folder_template": "",
        "folder_layout": "by_type",
        "archive_format": "tar",
        "auto_separate_forums": True,
        # --- clone ---
        "clone_destination": "me",
        "clone_method": "reupload",
        "clone_add_tag": True,
        "clone_keep_caption": True,
        "clone_albums": True,
        # --- media filters ---
        "extensions_input": "",
        "name_regex": "",
        "min_mib": 0.0,
        "max_mib": 0.0,
        # --- speed and safety ---
        "max_speed_mb": 0.0,
        "scan_limit": 0,
        "max_media_per_chat": 10000,
        "parallel_downloads": 4,
        "chunk_workers": 6,
        "chunk_size_kb": 1024,
        "pacing_ms": 95,
        "request_timeout_sec": 25.0,
        "lookup_timeout_sec": 60,
        "max_retries": 5,
        "max_flood_wait_minutes": 30,
        "album_probe_radius": 9,
        # --- file names ---
        "strip_chat_prefix": True,
        "clean_tags": True,
    }


def _coerce(value, template):
    """Give a value the type of its default (a <select> sends "512", not 512)."""
    if isinstance(template, bool):
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if isinstance(template, int):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return template
    if isinstance(template, float):
        try:
            return float(value)
        except (TypeError, ValueError):
            return template
    if isinstance(template, str):
        return str(value)
    return value


def drive_settings(drive_dir: str = "/content/drive/MyDrive/TelegramMediaTool") -> dict:
    """Colab: keep the login, the history and the settings on Google Drive.

    Downloads stay in /content (fast and local); the files you would hate to lose after a
    runtime reset live on Drive. One run is capped at 10 GB, which is as much as Drive
    takes comfortably in one go.
    """
    base = str(drive_dir).rstrip("/")
    return {
        "use_google_drive": True,
        "drive_dir": base,
        "data_dir": "/content",
        "history_db_path": f"{base}/tg_media_history.sqlite",
        "session_name": f"{base}/tg_session.session",
        "folder_template": "/content/telegram_downloads/{username}_{channel_id}",
        "session_limit_gb": 10.0,
    }


def normalize(values: dict | None) -> dict:
    """Fill in missing keys from the defaults; ignore keys we do not know."""
    out = defaults()
    for key, value in (values or {}).items():
        if key in out and value is not None:
            out[key] = _coerce(value, out[key])
    return out


def load(path: str | Path = SETTINGS_FILE) -> dict:
    """Read the settings file (or the defaults when there is none yet)."""
    path = Path(path)
    if path.exists():
        try:
            return normalize(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
    return defaults()


def save(values: dict, path: str | Path = SETTINGS_FILE) -> Path:
    """Write the settings file (UTF-8, pretty). Returns the path."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(normalize(values), indent=2, ensure_ascii=False), encoding="utf-8")
    return path


@dataclass(frozen=True)
class Cfg:
    """Validated, read-only copy of the settings. Everything else reads this."""

    links: tuple
    run_mode: str
    scan_mode: str
    text: bool
    captions: bool
    kinds: frozenset
    text_format: str
    topic_id: int
    topic_name: str
    session_limit_bytes: int
    download_order: str
    show_ledger: bool
    redownload_ids: frozenset
    remove_history_ids: frozenset
    redownload_missing: bool
    history_db: Path
    drive_dir: object
    folder_template: str
    folder_layout: str
    archive_format: str
    auto_separate_forums: bool
    clone_destination: str
    clone_method: str
    clone_add_tag: bool
    clone_keep_caption: bool
    clone_albums: bool
    extensions: frozenset
    regex: object
    min_mib: float
    max_mib: float
    scan_limit: int
    max_media_per_chat: int
    parallel_downloads: int
    chunk_workers: int
    chunk_size: int
    pacing_sec: float
    request_timeout: float
    lookup_timeout: float
    max_retries: int
    max_flood_wait: float
    album_radius: int
    max_speed_mb: float
    strip_chat_prefix: bool
    clean_tags: bool
    use_batches: bool
    batch_bytes: int
    work_dir: Path = Path(".")

    # ----- folders derived from the settings (one place to change them) -----
    @property
    def zip_dir(self) -> Path:
        return self.work_dir / "zips"

    @property
    def clone_tmp(self) -> Path:
        return self.work_dir / "clone_tmp"

    @property
    def batch_root(self) -> Path:
        """Folder that holds one sub-folder per batch."""
        root = Path(self.folder_template.split("{")[0])
        if root.resolve() in (Path("/"), Path("/content"), Path("/content/drive"), Path.home()):
            raise ValueError("⚙️ folder_template needs its own folder, e.g. ~/TelegramMediaTool/downloads/{username}_{channel_id}")
        return root / "batches"


def _id_set(name: str, raw) -> frozenset:
    tokens = [t for t in re.split(r"[\s,;]+", str(raw).strip()) if t]
    bad = [t for t in tokens if not t.isdecimal()]
    if bad:
        raise ValueError(f"⚙️ {name}: only message numbers are allowed, not {bad}")
    return frozenset(int(t) for t in tokens)


def _choice(name, value, allowed):
    if value not in allowed:
        raise ValueError(f"⚙️ {name} must be one of {allowed}, not {value!r}")
    return value


def build_config(values: dict, require_links: bool = True) -> Cfg:
    """Check the settings and explain any problem in plain words."""
    v = normalize(values)

    links = tuple(dict.fromkeys(x.strip() for x in re.split(r"[\n,;]+", str(v["links_input"])) if x.strip()))
    if not links and require_links:
        raise ValueError("⚙️ links_input is empty — paste at least one chat or post link.")
    mode = _choice("scan_mode", v["scan_mode"], ("selected", "media_only", "messages_only", "everything", "info_only"))
    run = _choice("run_mode", v["run_mode"], ("download", "clone"))

    flags = {
        "photo": v["dl_photos"],
        "video": v["dl_videos"],
        "audio": v["dl_audio"],
        "voice": v["dl_voice_notes"],
        "document": v["dl_documents"],
        "animation": v["dl_animations"],
        "sticker": v["dl_stickers"],
    }
    ticked = frozenset(k for k, on in flags.items() if on)
    text, captions, kinds = {
        "selected": (v["dl_text_messages"], v["dl_text_messages"] and v["include_captions"], ticked),
        "media_only": (False, False, ticked),
        "messages_only": (True, v["include_captions"], frozenset()),
        "everything": (True, True, ALL_KINDS),
        "info_only": (True, True, ALL_KINDS),
    }[mode]
    if not (text or captions or kinds):
        raise ValueError("⚙️ Nothing is selected. Tick text messages or at least one media type.")

    try:
        regex = re.compile(str(v["name_regex"]).strip(), re.I) if str(v["name_regex"]).strip() else None
    except re.error as exc:
        raise ValueError(f"⚙️ name_regex is not a valid pattern: {exc}") from None
    if v["max_mib"] and v["min_mib"] > v["max_mib"]:
        raise ValueError("⚙️ min_mib is larger than max_mib.")

    drive = None
    if v["use_google_drive"]:
        drive = Path(str(v["drive_dir"]).strip())
        if not str(drive).startswith("/content/drive/"):
            raise ValueError("⚙️ drive_dir must start with /content/drive/")
    elif v["downloads_to_drive"]:
        raise ValueError("⚙️ downloads_to_drive needs use_google_drive ticked.")
    work = Path(str(v["data_dir"]).strip() or data_dir())
    # an empty path means "inside the data folder", so changing data_dir moves both of them
    template = str(v["folder_template"]).strip() or str(work / "downloads" / "{username}_{channel_id}")
    if v["downloads_to_drive"]:
        template = str(drive / "downloads" / "{username}_{channel_id}")
    try:
        template.format(username="x", channel_id="1")
    except (KeyError, IndexError, ValueError):
        raise ValueError("⚙️ folder_template may only use {username} and {channel_id}.") from None

    removal = _id_set("remove_history_ids", v["remove_history_ids"])
    if removal and not v["confirm_remove_history"]:
        print("⚠️ remove_history_ids is IGNORED until you also tick confirm_remove_history.")
        removal = frozenset()

    chunk = max([s for s in CHUNK_SIZES_KB if s <= int(v["chunk_size_kb"])] or [64])
    return Cfg(
        links=links,
        run_mode=run,
        scan_mode=mode,
        text=bool(text),
        captions=bool(captions),
        kinds=kinds,
        text_format=_choice("text_format", v["text_format"], ("both", "txt", "json")),
        topic_id=max(0, int(v["target_topic_id"] or 0)),
        topic_name=str(v["target_topic_name"]).strip().lower(),
        session_limit_bytes=int(max(0.0, float(v["session_limit_gb"])) * GB),
        download_order=_choice("download_order", v["download_order"], ("oldest_first", "newest_first")),
        show_ledger=bool(v["show_ledger"]),
        redownload_ids=_id_set("redownload_ids", v["redownload_ids"]),
        remove_history_ids=removal,
        redownload_missing=bool(v["redownload_missing_files"]),
        history_db=Path(str(v["history_db_path"]).strip() or (work / "tg_media_history.sqlite")),
        drive_dir=drive,
        folder_template=template,
        folder_layout=_choice("folder_layout", v["folder_layout"], ("by_type", "single")),
        archive_format=_choice("archive_format", v.get("archive_format", "tar"), ("tar", "zip")),
        auto_separate_forums=bool(v["auto_separate_forums"]),
        clone_destination=str(v["clone_destination"]).strip(),
        clone_method=_choice("clone_method", v["clone_method"], ("reupload", "forward")),
        clone_add_tag=bool(v["clone_add_tag"]),
        clone_keep_caption=bool(v["clone_keep_caption"]),
        clone_albums=bool(v["clone_albums"]),
        extensions=frozenset(e.strip().lower().lstrip(".") for e in str(v["extensions_input"]).split(",") if e.strip()),
        regex=regex,
        min_mib=max(0.0, float(v["min_mib"])),
        max_mib=max(0.0, float(v["max_mib"])),
        scan_limit=max(0, int(v["scan_limit"])),
        max_media_per_chat=max(1, int(v["max_media_per_chat"])),
        parallel_downloads=max(1, min(int(v["parallel_downloads"]), 8)),
        chunk_workers=max(1, min(int(v["chunk_workers"]), 16)),
        chunk_size=chunk * 1024,
        pacing_sec=max(0, float(v["pacing_ms"])) / 1000.0,
        request_timeout=max(5.0, float(v["request_timeout_sec"])),
        lookup_timeout=max(5.0, float(v["lookup_timeout_sec"])),
        max_retries=max(1, int(v["max_retries"])),
        max_flood_wait=max(1, int(v["max_flood_wait_minutes"])) * 60,
        album_radius=max(0, min(int(v["album_probe_radius"]), 10)),
        strip_chat_prefix=bool(v["strip_chat_prefix"]),
        clean_tags=bool(v["clean_tags"]),
        max_speed_mb=max(0.0, float(v["max_speed_mb"])),
        use_batches=bool(v["use_batches"]),
        batch_bytes=max(1, int(float(v["batch_gb"]) * GB)),
        work_dir=work,
    )


def tweak(cfg: Cfg, **changes) -> Cfg:
    """Small read-only edit, e.g. ``tweak(cfg, scan_limit=0)``."""
    return replace(cfg, **changes)
