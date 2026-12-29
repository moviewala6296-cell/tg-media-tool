"""What a message is, and what it should be called on disk."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from telethon.tl import types

from .settings import KIND_FOLDERS
from .util import safe_part


@dataclass
class Source:
    """Where a message came from: chat + topic + the folders derived from it."""

    cid: str  # marked chat ID, e.g. -1001234567890 (database key)
    entity: object
    title: str
    folder_name: str
    topic_id: object = None
    topic: object = None


@dataclass
class Item:
    """One message we want to save or clone."""

    msg: object
    src: Source
    kind: object  # media kind, or None for a text-only message
    target: object = None
    cached: bool = False  # message came from the saved list, so its file link may be old


def media_kind(msg):
    """Kind of downloadable file, or None. Link previews are NOT files — those are text messages."""
    if not isinstance(getattr(msg, "media", None), (types.MessageMediaPhoto, types.MessageMediaDocument)):
        return None
    if msg.file is None:  # e.g. expired media
        return None
    if msg.photo:
        return "photo"
    if msg.sticker:
        return "sticker"
    if msg.gif:
        return "animation"
    if msg.voice:
        return "voice"
    if msg.video or msg.video_note:
        return "video"
    if msg.audio:
        return "audio"
    return "document"


def message_text(msg) -> str:
    return getattr(msg, "message", None) or ""


def media_id(msg) -> str:
    """Telegram's ID of the attached file; it changes if the attachment is replaced."""
    obj = msg.photo or msg.document
    return str(obj.id) if obj else ""


def media_size(msg) -> int:
    return int(getattr(msg.file, "size", 0) or 0) if msg.file else 0


def category_of(msg) -> str:
    """Folder name for the file type ('videos', 'pdfs', 'documents' …)."""
    kind = media_kind(msg)
    if kind == "document":
        mime = (msg.document.mime_type or "").lower()
        if "pdf" in mime or (msg.file.name or "").lower().endswith(".pdf"):
            return "pdfs"
    return KIND_FOLDERS.get(kind, "other_media")


def format_clean_filename(msg, cfg) -> str:
    """A tidy file name for a message's attachment."""
    raw = msg.file.name or f"media_{msg.id}{msg.file.ext or '.bin'}"
    p = Path(raw)
    ext = safe_part(p.suffix or msg.file.ext or ".bin", 20).lower()
    ext = ext if ext.startswith(".") else "." + ext
    stem = p.stem
    if cfg.clean_tags:
        stem = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", stem)
    stem = re.sub(r"[._\s-]+", "_", safe_part(stem)).strip("._- ") or f"media_{msg.id}"
    name = f"{stem}{ext}"
    return name if cfg.strip_chat_prefix else f"{msg.chat_id}_{msg.id}_{name}"


def filter_reason(msg, cfg):
    """None if the file should be saved, otherwise why it is skipped."""
    kind = media_kind(msg)
    if kind not in cfg.kinds:
        return f"{kind} not ticked"
    name = format_clean_filename(msg, cfg)
    original = msg.file.name or name
    if cfg.extensions and Path(name).suffix.lstrip(".") not in cfg.extensions:
        return "extension filter"
    if cfg.regex and not (cfg.regex.search(name) or cfg.regex.search(original)):
        return "name filter"
    mib = media_size(msg) / 1_048_576
    if cfg.min_mib and mib < cfg.min_mib:
        return "smaller than min_mib"
    if cfg.max_mib and mib > cfg.max_mib:
        return "larger than max_mib"
    return None
