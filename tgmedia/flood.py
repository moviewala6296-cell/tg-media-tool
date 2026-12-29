"""Flood control: spacing, cooldowns and retries.

One ``FloodGate`` is shared by every worker.  It does three things:

* spaces ordinary API calls by ``pacing_sec`` (``wait(paced=True)``);
* during a Telegram cooldown, pauses *every* worker and never shortens it;
* applies an optional user speed limit (``max_speed_mb``) to file chunks.

It deliberately does NOT keep a remembered "safe speed": a single FloodWait used
to drop the whole run (and every later run) to a few MB/s.  A cooldown is waited
out and then downloads go back to full speed.
"""
from __future__ import annotations

import asyncio
import time

from telethon import errors

from .util import say, human_time


class StopSession(BaseException):
    """The whole run must stop. BaseException, so per-file handlers cannot swallow it."""


FLOOD_ERRORS = (errors.FloodWaitError, errors.FloodPremiumWaitError, errors.SlowModeWaitError)


class ShortChunk(IOError):
    """Telegram returned fewer bytes than expected."""


TRANSIENT_ERRORS = (
    ConnectionError,
    TimeoutError,
    asyncio.TimeoutError,
    asyncio.IncompleteReadError,
    errors.ServerError,
    errors.TimedOutError,
    errors.RpcCallFailError,
    ShortChunk,
)


class FloodGate:
    """One shared gate: spaces requests and pauses EVERY worker during a cooldown."""

    def __init__(self, pacing_sec: float, max_wait: float, db=None):
        self.pacing, self.max_wait, self.db = pacing_sec, max_wait, db
        self._lock = asyncio.Lock()
        self._next = self._last_report = 0.0
        # Optional speed limit for file chunks, in MB/s (0 = no limit)
        self.limit_mb, self.chunk_mb = 0.0, 0.5
        self._next_chunk = 0.0
        # The rate Telegram allowed in THIS run (0 = not measured, no ceiling).
        # Nothing here is stored: a new run always starts at full speed.
        self.auto_mb = 0.0
        self._bytes, self._since = 0, None
        self._calm_since = time.monotonic()
        self._flood_count = 0
        saved = float(db.get_meta("cooldown_until", 0)) if db else 0.0
        self._until = time.monotonic() + max(0.0, saved - time.time())

    # ---------- what Telegram allowed so far in THIS run ----------
    def note(self, nbytes: int):
        """Count what was downloaded, to measure the rate Telegram allows."""
        if self._since is None:
            self._since = time.monotonic()
        self._bytes += nbytes

    def ease_off(self, wait_seconds: float = 0.0):
        """A download pause: set this run's ceiling from what Telegram just allowed.

        The ceiling is the measured rate (bytes since the last pause / the time that took,
        pause included) with a 10 % margin. It is never below 1 MB/s, it is not stored, and
        it fades away again after a calm stretch — so the next run starts at full speed.
        """
        now = time.monotonic()
        elapsed = (now - self._since) if self._since else 0.0
        if self._since and self._bytes >= 10 * 1_048_576 and elapsed > 1:
            allowed = self._bytes / 1_048_576 / (elapsed + wait_seconds)
            self.auto_mb = max(1.0, allowed * 0.9)
        else:                                   # too little data to measure
            self.auto_mb = max(1.0, (self.auto_mb or 8.0) * 0.6)
        self._bytes, self._since = 0, None
        self._calm_since = now

    def maybe_speed_up(self):
        """20 s without a pause: allow 10 % more again (this run only)."""
        if not self.auto_mb:
            return
        if time.monotonic() - self._calm_since > 20:
            self.auto_mb *= 1.10
            self._calm_since = time.monotonic()
            if self.auto_mb > 60:               # it was never a real limit
                self.auto_mb = 0.0

    def remaining(self) -> float:
        """Seconds left of the current Telegram cooldown."""
        return max(0.0, self._until - time.monotonic())

    def trip(self, seconds: float, what: str):
        """Record a server-requested pause (never shortened)."""
        seconds = max(1.0, float(seconds)) + 1.0
        new_wave = not self.remaining()  # many requests hit the same pause: react once
        longer = seconds > self.remaining() + 1.5
        if what.startswith("download") and new_wave:
            self._flood_count += 1
            self.ease_off(seconds)                       # this run only
            if self._flood_count >= 3:                   # it keeps happening: back off further
                seconds += min(120.0, 20.0 * (self._flood_count - 2))
        self._until = max(self._until, time.monotonic() + seconds)
        if self.db:
            self.db.set_meta("cooldown_until", time.time() + self.remaining())
        if new_wave or longer:
            say(f"⏳ Telegram asked for a {human_time(seconds)} pause ({what}).")

    @property
    def speed_cap(self) -> float:
        """MB/s ceiling: the user's setting, or this run's measured rate (0 = unlimited)."""
        caps = [v for v in (self.limit_mb, self.auto_mb) if v > 0]
        return min(caps) if caps else 0.0

    @property
    def gap(self) -> float:
        """Seconds between chunk requests (0 = no limit)."""
        return self.chunk_mb / self.speed_cap if self.speed_cap else 0.0

    async def _chunk_slot(self):
        """Reserve the next chunk slot; True = go now, False = slept and retry."""
        if not self.gap:
            return True
        async with self._lock:
            delay = self._next_chunk - time.monotonic()
            if delay <= 0:
                self._next_chunk = time.monotonic() + self.gap
                return True
        await asyncio.sleep(delay)
        return False

    async def wait(self, paced=True):
        """Wait out any cooldown. Lookups are also spaced out; file chunks (paced=False) are not."""
        while True:
            left = self.remaining()
            if left > self.max_wait:
                raise StopSession(
                    f"⏳ Telegram cooldown: {human_time(left)} left. Nothing is lost — run again after that time."
                )
            if left > 0:
                if time.monotonic() - self._last_report >= 30:
                    self._last_report = time.monotonic()
                    say(f"⏳ Waiting for Telegram: {human_time(left)} remaining…")
                await asyncio.sleep(min(left, 2.0))
                continue
            if not paced:  # file chunks: paced only by a ceiling (user or measured)
                self.maybe_speed_up()
                if await self._chunk_slot() and not self.remaining():
                    return
                continue
            async with self._lock:
                delay = self._next - time.monotonic()
                if delay <= 0 and not self.remaining():
                    self._next = time.monotonic() + self.pacing
                    return
            await asyncio.sleep(max(0.01, delay))


def handle_flood(gate: FloodGate, exc, what: str):
    """Remember a FloodWait from Telegram."""
    gate.trip(getattr(exc, "seconds", 30), what)


async def tg_call(gate, cfg, factory, what: str, *, timeout=None, retries=None):
    """Run one Telegram request: obey FloodWait, retry network errors a limited number of times."""
    retries = cfg.max_retries if retries is None else retries
    attempt = floods = 0
    while True:
        await gate.wait()
        try:
            return await (asyncio.wait_for(factory(), timeout) if timeout else factory())
        except FLOOD_ERRORS as exc:
            floods += 1
            handle_flood(gate, exc, what)
            if floods >= 20:
                raise StopSession("⏳ Telegram keeps asking to wait. Please try again later.")
        except errors.PeerFloodError:
            raise StopSession("🛑 Telegram has limited this account (PEER_FLOOD). Stop and try much later.")
        except TRANSIENT_ERRORS as exc:
            attempt += 1
            if attempt > retries:
                raise
            say(f"🔁 Network problem during {what}: {type(exc).__name__}. Retry {attempt}/{retries}.")
            await asyncio.sleep(min(2**attempt, 20))
