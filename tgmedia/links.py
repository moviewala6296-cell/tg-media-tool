"""Reading a Telegram link. Pure text work — no network, no Telethon."""
from __future__ import annotations

import re

_HOST = r"^(?:https?://)?(?:www\.)?(?:t|telegram)\.me/"
_END = r"/?(?:[?#].*)?$"

# Order matters: the first pattern that matches wins.
LINK_PATTERNS = [
    ("web_chat", re.compile(r"^https?://web\.telegram\.org/[akz]/#(-?\d+)$", re.I)),
    ("priv_topic_post", re.compile(_HOST + r"c/(\d+)/(\d+)/(\d+)" + _END, re.I)),
    ("priv_post", re.compile(_HOST + r"c/(\d+)/(\d+)" + _END, re.I)),
    ("priv_chat", re.compile(_HOST + r"c/(\d+)" + _END, re.I)),
    ("pub_topic_post", re.compile(_HOST + r"(?!c/)(\w+)/(\d+)/(\d+)" + _END, re.I)),
    ("pub_post", re.compile(_HOST + r"(?:s/)?(?!c/)(\w+)/(\d+)" + _END, re.I)),
    ("username", re.compile(_HOST + r"(?!c/|joinchat)([A-Za-z]\w{3,})" + _END, re.I)),
    ("username", re.compile(r"^@?([A-Za-z]\w{3,})$")),
    ("raw_chat_id", re.compile(r"^(-?\d{5,})$")),
]


def detect_source_pattern(link: str):
    """(kind, info) for one link. kind == 'unknown' when nothing matches."""
    s = (link or "").strip()
    for kind, pattern in LINK_PATTERNS:
        m = pattern.match(s)
        if not m:
            continue
        g = m.groups()
        if kind in ("web_chat", "raw_chat_id"):
            return kind, {"raw_id": int(g[0])}
        if kind == "priv_topic_post":
            return kind, {"channel_id": int(g[0]), "topic_id": int(g[1]), "msg_id": int(g[2])}
        if kind == "priv_post":
            return kind, {"channel_id": int(g[0]), "msg_id": int(g[1])}
        if kind == "priv_chat":
            return kind, {"channel_id": int(g[0])}
        if kind == "pub_topic_post":
            return kind, {"entity": g[0], "topic_id": int(g[1]), "msg_id": int(g[2])}
        if kind == "pub_post":
            return kind, {"entity": g[0], "msg_id": int(g[1])}
        return kind, {"entity": g[0]}
    return "unknown", {"raw": s}


def whole_chat(link: str) -> str:
    """A post link → its chat link. Topic and batch actions must read the whole channel."""
    kind, info = detect_source_pattern(link)
    if kind in ("priv_post", "priv_topic_post"):
        return f"https://t.me/c/{info['channel_id']}"
    if kind in ("pub_post", "pub_topic_post"):
        return f"https://t.me/{info['entity']}"
    return link


def parse_links(text: str) -> tuple:
    """'a, b\\nc' → ('a', 'b', 'c'), duplicates removed, order kept."""
    return tuple(dict.fromkeys(x.strip() for x in re.split(r"[\n,;]+", str(text or "")) if x.strip()))
