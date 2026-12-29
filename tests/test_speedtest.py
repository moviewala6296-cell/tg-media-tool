"""The one-off speed check: measuring, and the plain-words verdict."""
from __future__ import annotations

import asyncio
import time

from conftest import fake_message

from tgmedia import speedtest
from tgmedia.flood import FloodGate
from tgmedia.history import HistoryDB
from tgmedia.settings import build_config, defaults

MB = 1024 * 1024


def cfg_for(tmp_path, **over):
    values = defaults()
    values.update(
        links_input="https://t.me/c/1234567890/45",
        data_dir=str(tmp_path),
        history_db_path=str(tmp_path / "history.sqlite"),
        folder_template=str(tmp_path / "downloads" / "{username}_{channel_id}"),
    )
    values.update(over)
    return build_config(values)


def test_measure_reads_only_a_small_budget(tmp_path, fake_client):
    data = b"x" * (4 * MB)
    client = fake_client(data)
    cfg = cfg_for(tmp_path)
    msg = fake_message(len(data))
    result = asyncio.run(speedtest.measure(msg, FloodGate(0, 60), cfg, budget_bytes=1 * MB, budget_seconds=30))
    assert result["bytes"] == 1 * MB, "the check stops at its small budget"
    assert client.calls == 2, "512 KB per request, so two requests for 1 MB"
    assert result["mbps"] > 0 and result["flood_wait"] == 0


def test_measure_stops_at_the_file_end(tmp_path, fake_client):
    data = b"y" * 700_000
    fake_client(data)
    cfg = cfg_for(tmp_path)
    msg = fake_message(len(data))
    result = asyncio.run(speedtest.measure(msg, FloodGate(0, 60), cfg, budget_bytes=8 * MB, budget_seconds=30))
    assert result["bytes"] == len(data)


def test_verdict_names_telegram_limit():
    lines = speedtest.verdict({"mbps": 2.0, "flood_wait": 30.0}, ping=120.0)
    text = " ".join(lines)
    assert "Telegram's speed limit" in text and "non-Premium" in text


def test_verdict_blames_the_network_when_slow_and_no_pause():
    lines = speedtest.verdict({"mbps": 0.4, "flood_wait": 0.0}, ping=950.0)
    text = " ".join(lines)
    assert "network" in text and "Round-trip time is high" in text


def test_verdict_says_the_link_is_fine_when_fast():
    text = " ".join(speedtest.verdict({"mbps": 18.0, "flood_wait": 0.0}, ping=90.0))
    assert "Good speed" in text and "Nothing was changed" in text


def test_verdict_mentions_a_user_speed_limit():
    text = " ".join(speedtest.verdict({"mbps": 4.0, "flood_wait": 0.0}, ping=90.0, limit_mb=4.0))
    assert "max_speed_mb = 4.0" in text


def test_pick_test_message_is_empty_on_a_fresh_database(tmp_path):
    db = HistoryDB(tmp_path / "h.sqlite")
    assert speedtest.pick_test_message(db) is None
    db.close()


def test_pick_test_message_ignores_junk_rows(tmp_path):
    db = HistoryDB(tmp_path / "h.sqlite")
    with db.conn:
        db.conn.execute("INSERT INTO scan_msgs VALUES('k',1,?, 't','f',0,NULL)", (b"not a message",))
    assert speedtest.pick_test_message(db) is None, "a damaged cache row must not crash the check"
    db.close()


def test_speedtest_is_an_action_and_a_cli_command():
    from tgmedia import app, cli

    assert "speedtest" in app.ACTIONS
    assert "speedtest" in cli.build_parser()._subparsers._group_actions[0].choices


class ExpiringClient:
    """Fails once with an expired file reference, then serves the bytes."""

    def __init__(self, data):
        from types import SimpleNamespace

        from conftest import FakeClient

        self.inner = FakeClient(data)
        self.session = SimpleNamespace(dc_id=2)
        self.calls = 0

    async def __call__(self, request):
        from telethon import errors

        self.calls += 1
        if self.calls == 1:
            raise errors.FileReferenceExpiredError(request=None)
        return await self.inner(request)


def test_expired_file_reference_is_refreshed_once(tmp_path, monkeypatch):
    from tgmedia import runtime

    data = b"z" * (1 * MB)
    client = ExpiringClient(data)
    runtime.client = client
    refreshed = []
    monkeypatch.setattr(speedtest, "refresh_message", lambda msg, cfg, gate: _same(msg, refreshed))
    cfg = cfg_for(tmp_path)
    msg = fake_message(len(data))
    result = asyncio.run(speedtest.measure_with_refresh(msg, FloodGate(0, 60), cfg))
    assert refreshed == [1], "the message was re-read once"
    assert result["bytes"] == 1 * MB and client.calls == 3, "one failed request + two 512 KB chunks"
    runtime.client = None


async def _same(msg, seen):
    seen.append(1)
    return msg


def test_the_ceiling_comes_from_what_telegram_allowed():
    gate = FloodGate(0, 60)
    gate.chunk_mb = 1.0
    gate.note(30 * 1_048_576)          # 30 MB downloaded ...
    gate._since = time.monotonic() - 10  # ... in 10 seconds
    gate.ease_off(5)                    # then Telegram asked for 5 s
    # 30 MB / (10 s + 5 s) = 2 MB/s allowed, with a 10 % margin
    assert abs(gate.auto_mb - 1.8) < 0.2
    assert gate.speed_cap == gate.auto_mb
    assert gate.gap == 1.0 / gate.speed_cap


def test_the_ceiling_never_drops_below_one_mb_and_recovers():
    gate = FloodGate(0, 60)
    for _ in range(6):                  # a bad patch: pause after pause, no data to measure
        gate.ease_off(2)
        assert gate.auto_mb >= 1.0, "never below 1 MB/s"
    gate._calm_since = time.monotonic() - 21
    before = gate.auto_mb
    gate.maybe_speed_up()
    assert gate.auto_mb == before * 1.10, "10 % more after 20 calm seconds"
    gate.auto_mb = 59.0
    gate._calm_since = time.monotonic() - 21
    gate.maybe_speed_up()
    assert gate.auto_mb == 0.0, "back to unlimited once it is high enough"


def test_repeated_pauses_back_off_further():
    gate = FloodGate(0, 60)
    gate.trip(5, "download #1")
    first = gate.remaining()
    gate._until = 0.0                      # the wave ends
    gate.trip(5, "download #2")
    second = gate.remaining()
    gate._until = 0.0
    gate.trip(5, "download #3")            # third time in one run: wait longer
    third = gate.remaining()
    assert second >= first and third > second + 5


def test_the_user_ceiling_wins_when_it_is_lower():
    gate = FloodGate(0, 60)
    gate.limit_mb = 2.0
    gate.auto_mb = 10.0
    assert gate.speed_cap == 2.0
