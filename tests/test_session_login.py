"""Login behaviour: "safe to run again", and the old client is closed before a new one."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from telethon.errors import RPCError

from tgmedia import runtime, session


class FakeTG:
    """A stand-in TelegramClient that records what was done to it."""

    def __init__(self, authorized=True, connected=True, broken=False):
        self.authorized = authorized
        self.connected = connected
        self.broken = broken  # get_me() raises: a stale client from an earlier run
        self.disconnected = False
        self.started = False
        self.code_sent = None

    def is_connected(self):
        return self.connected

    async def connect(self):
        if self.broken:
            raise ConnectionError("cannot connect")
        self.connected = True

    async def disconnect(self):
        self.connected = False
        self.disconnected = True

    async def is_user_authorized(self):
        return self.authorized

    async def get_me(self):
        if self.broken:
            raise ConnectionError("stale connection")
        if not self.authorized:  # what Telethon does for a session that is not logged in
            raise RPCError(None, "AUTH_KEY_UNREGISTERED", 401)
        return SimpleNamespace(first_name="Movie")

    async def start(self, phone=None):
        self.started = True
        self.authorized = True

    async def send_code_request(self, phone):
        self.code_sent = phone
        return SimpleNamespace(phone_code_hash="hash123")

    async def sign_in(self, **kw):
        self.authorized = True
        return SimpleNamespace(first_name="Movie")


@pytest.fixture()
def clean_runtime():
    old = runtime.client
    runtime.client = None
    yield
    runtime.client = old


def test_we_call_a_method_that_really_exists_on_telethon_client():
    """Telethon 1.46 has is_user_authorized(); is_authorized() raises AttributeError."""
    from telethon import TelegramClient

    from tgmedia import session

    assert hasattr(TelegramClient, "is_user_authorized")
    assert not hasattr(TelegramClient, "is_authorized")
    assert callable(session.is_logged_in)


def test_is_logged_in_uses_is_user_authorized(clean_runtime):
    assert asyncio.run(session.is_logged_in(FakeTG(authorized=True))) is True
    assert asyncio.run(session.is_logged_in(FakeTG(authorized=False))) is False


def test_already_logged_in_true_for_a_working_client(clean_runtime):
    runtime.client = FakeTG()
    assert asyncio.run(session.already_logged_in()) is True


def test_already_logged_in_false_without_a_client(clean_runtime):
    assert asyncio.run(session.already_logged_in()) is False


def test_already_logged_in_false_for_a_stale_client(clean_runtime):
    runtime.client = FakeTG(broken=True)
    assert asyncio.run(session.already_logged_in()) is False


def test_login_again_does_nothing_when_already_logged_in(clean_runtime, monkeypatch):
    client = FakeTG()
    runtime.client = client

    def boom(*a, **k):
        raise AssertionError("a new client must not be created while the old one works")

    monkeypatch.setattr(session, "_new_client", boom)
    out = asyncio.run(session.login_interactive(1, "hash", "tg_session"))
    assert out["already"] is True and out["name"] == "Movie"
    assert runtime.client is client and not client.disconnected


def test_login_disconnects_the_old_client_first(clean_runtime, monkeypatch):
    old = FakeTG(broken=True)  # what a Colab reset / dropped connection leaves behind
    runtime.client = old
    fresh = FakeTG(authorized=False)

    def make(*a, **k):
        return fresh

    monkeypatch.setattr(session, "_new_client", make)
    out = asyncio.run(session.login_interactive(1, "hash", "tg_session"))
    assert old.disconnected is True, "the old login must be closed"
    assert runtime.client is fresh and fresh.started is True
    assert out == {"ok": True, "already": False, "name": "Movie"}


def test_connect_reuses_a_logged_in_client(clean_runtime, monkeypatch):
    client = FakeTG()
    runtime.client = client
    monkeypatch.setattr(session, "_new_client", lambda *a, **k: pytest.fail("must not build a client"))
    assert asyncio.run(session.connect(1, "hash")) is client


def test_connect_replaces_an_unauthorised_client_and_raises(clean_runtime, monkeypatch):
    old = FakeTG(authorized=False)
    runtime.client = old
    fresh = FakeTG(authorized=False)
    monkeypatch.setattr(session, "_new_client", lambda *a, **k: fresh)
    with pytest.raises(PermissionError):
        asyncio.run(session.connect(1, "hash"))
    assert old.disconnected is True
    assert runtime.client is fresh


def test_send_code_says_already_when_logged_in(clean_runtime):
    runtime.client = FakeTG()
    out = asyncio.run(session.send_code(1, "hash", "tg_session", "+910000000000"))
    assert out["already"] is True


def test_send_code_replaces_a_dead_client_and_keeps_the_hash(clean_runtime, monkeypatch):
    old = FakeTG(connected=False, broken=True)  # cannot connect any more
    runtime.client = old
    fresh = FakeTG(authorized=False)
    monkeypatch.setattr(session, "_new_client", lambda *a, **k: fresh)
    out = asyncio.run(session.send_code(1, "hash", "tg_session", "+910000000000"))
    assert old.disconnected is True and fresh.code_sent == "+910000000000"
    assert out["sent"] is True and session._PENDING["phone_code_hash"] == "hash123"
    session._PENDING.clear()


def test_login_with_session_file_uses_it_and_says_who(clean_runtime, tmp_path, monkeypatch):
    sess = tmp_path / "default_session.session"
    sess.write_bytes(b"x")
    fresh = FakeTG(authorized=True)
    monkeypatch.setattr(session, "_new_client", lambda *a, **k: fresh)
    out = asyncio.run(session.login_with_session(1, "hash", str(sess)))
    assert out == {"ok": True, "name": "Movie", "session": str(sess)}
    assert runtime.client is fresh


def test_login_with_session_needs_no_extension(clean_runtime, tmp_path, monkeypatch):
    sess = tmp_path / "default_session.session"
    sess.write_bytes(b"x")
    fresh = FakeTG(authorized=True)
    monkeypatch.setattr(session, "_new_client", lambda *a, **k: fresh)
    out = asyncio.run(session.login_with_session(1, "hash", str(tmp_path / "default_session")))
    assert out["ok"] is True


def test_login_with_a_missing_session_file_says_so(clean_runtime, tmp_path):
    with pytest.raises(ValueError, match="Session file not found"):
        asyncio.run(session.login_with_session(1, "hash", str(tmp_path / "nope.session")))
    with pytest.raises(ValueError, match="is a folder"):
        asyncio.run(session.login_with_session(1, "hash", str(tmp_path)))
    with pytest.raises(ValueError, match="Type the path"):
        asyncio.run(session.login_with_session(1, "hash", "  "))


def test_login_with_a_session_that_is_not_logged_in_explains_it(clean_runtime, tmp_path, monkeypatch):
    sess = tmp_path / "old.session"
    sess.write_bytes(b"x")
    fresh = FakeTG(authorized=False)          # e.g. made with a different api_id
    monkeypatch.setattr(session, "_new_client", lambda *a, **k: fresh)
    with pytest.raises(ValueError, match="not logged in"):
        asyncio.run(session.login_with_session(1, "hash", str(sess)))
    assert fresh.disconnected is True and runtime.client is None


def test_submit_code_signs_in(clean_runtime):
    runtime.client = FakeTG(authorized=False)
    session._PENDING.update(phone="+910000000000", phone_code_hash="hash123")
    out = asyncio.run(session.submit_code("12345"))
    assert out["ok"] is True and runtime.client.authorized is True
    session._PENDING.clear()
