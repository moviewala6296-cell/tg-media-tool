"""Shared test helpers: a fake Telethon client so the engine can run with no network."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from tgmedia import runtime
from tgmedia.progress import NullSink, set_sink


class FakeResult:
    """What GetFileRequest returns: an object with .bytes."""

    def __init__(self, data: bytes):
        self.bytes = data


class FakeClient:
    """Stands in for TelegramClient: serves bytes for GetFileRequest, counts calls."""

    def __init__(self, data: bytes, dc_id: int = 2, delay: float = 0.0):
        self.data = data
        self.session = SimpleNamespace(dc_id=dc_id)
        self.calls = 0
        self.delay = delay

    async def __call__(self, request):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        offset, limit = request.offset, request.limit
        return FakeResult(self.data[offset : offset + limit])

    def is_connected(self):
        return True

    async def connect(self):
        return None


def fake_message(size: int, msg_id: int = 7, doc_id: int = 12345, dc_id: int = 2):
    """A message with one document of `size` bytes."""
    doc = SimpleNamespace(id=doc_id, access_hash=67890, file_reference=b"", dc_id=dc_id, mime_type="video/mp4")
    file = SimpleNamespace(size=size, name="lecture_01.mp4", ext=".mp4")
    return SimpleNamespace(
        id=msg_id,
        photo=None,
        document=doc,
        file=file,
        media=None,
        chat_id=-1001234567890,
        date=None,
        message="",
        entities=[],
        grouped_id=None,
    )


@pytest.fixture()
def fake_client():
    """Install a fake client in runtime and remove it afterwards."""
    old_client, old_sink = runtime.client, None
    set_sink(NullSink())

    def install(data: bytes, **kw):
        client = FakeClient(data, **kw)
        runtime.client = client
        return client

    yield install
    runtime.client = old_client
    set_sink(NullSink())
