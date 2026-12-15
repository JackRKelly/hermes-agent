"""A provider usage wall holds the chat's messages: one reply, replay on a freed login, silent
re-walls, and one give-up line after 24 hours. A transient throttle is never held."""

import asyncio
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from gateway import usage_wall_hold as uwh
from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource

pytestmark = pytest.mark.asyncio

CHICAGO = ZoneInfo("America/Chicago")
KEY = "agent:main:telegram:dm:c1"
# Dec 15 2026 12:00 CT; the wall resets at 3:10pm CT the same day.
NOW = datetime(2026, 12, 15, 12, 0, tzinfo=CHICAGO).timestamp()
RESET = datetime(2026, 12, 15, 15, 10, tzinfo=CHICAGO).timestamp()

WALL = {
    "failed": True, "failure_reason": "rate_limit", "provider": "anthropic",
    "error": "HTTP 429: You've hit your 5-hour limit, resets 3:10pm (America/Chicago)",
    "final_response": (
        "Anthropic rate-limited every one of 3 attempts.\n\nProvider said: You've hit your 5-hour "
        "limit, resets 3:10pm (America/Chicago)"
    ),
}
THROTTLE = {
    "failed": True, "failure_reason": "rate_limit", "provider": "anthropic",
    "error": "HTTP 429: This request would exceed your account's rate limit. Please try again later.",
    "final_response": "Anthropic rate-limited every one of 3 attempts.",
}


def _event(text):
    return MessageEvent(text=text, source=SessionSource(platform=Platform.TELEGRAM, chat_id="c1"))


class _Adapter:
    """Plays each replayed turn through the same seams the runner calls, per a script of outcomes."""

    def __init__(self, runner_ref, script):
        self._runner_ref, self.script = runner_ref, script
        self.ran, self.sent = [], []

    async def handle_message(self, event):
        runner = self._runner_ref()
        outcome = self.script.pop(0) if self.script else "ok"
        self.ran.append((event.text, outcome))
        if outcome == "wall":
            assert uwh.on_turn_failed(runner, WALL, event, KEY, "raw failure") == ""
        uwh.turn_ended(runner, KEY, event)

    async def send(self, chat_id, text, metadata=None):
        self.sent.append(text)


def _setup(script=(), start=NOW):
    clock = SimpleNamespace(t=start, sleeps=[])

    async def sleep(seconds):
        clock.sleeps.append(seconds)
        clock.t += seconds
        await asyncio.sleep(0)

    runner = SimpleNamespace(_thread_metadata_for_source=lambda source, anchor: None)
    adapter = _Adapter(lambda: runner, list(script))
    runner._delivery_adapter_for = lambda source: adapter
    runner._usage_wall_holds = uwh.UsageWallHolds(clock=lambda: clock.t, sleep=sleep)
    return runner, adapter, clock


@pytest.fixture(autouse=True)
def _chicago(monkeypatch):
    monkeypatch.setattr("hermes_time.get_timezone", lambda: CHICAGO)


def test_wall_needs_the_limit_sentence_not_just_a_rate_limit():
    assert uwh.is_usage_wall(WALL)
    assert not uwh.is_usage_wall(THROTTLE)
    assert not uwh.is_usage_wall({**WALL, "failure_reason": "billing"})
    assert not uwh.is_usage_wall(None)


def test_reply_names_the_reset_in_the_session_zone_or_says_for_now():
    assert "Still out of OpenRouter after 24 hours" in uwh.gave_up_reply(1, "openrouter", expired=True)
    assert uwh.held_reply("anthropic", RESET, NOW, CHICAGO) == (
        "Out of Claude until about 3:10pm CT. I'll answer this as soon as a login frees up.")
    assert uwh.held_reply("anthropic", None, NOW, CHICAGO) == (
        "Out of Claude for now. I'll answer this as soon as a login frees up.")
    assert uwh.reset_epoch(WALL, NOW, CHICAGO) == RESET


async def test_several_walled_messages_get_exactly_one_reply():
    runner, _adapter, _clock = _setup()
    first = uwh.on_turn_failed(runner, WALL, _event("we back?"), KEY, "raw failure")
    assert first == "Out of Claude until about 3:10pm CT. I'll answer this as soon as a login frees up."
    # Later messages in the outage are taken at admission with no reply, in order.
    assert uwh.intercept(runner, _event("hello?"), KEY) is True
    assert uwh.intercept(runner, _event("anyone?"), KEY) is True
    # A queued turn that was already admitted and walls too is held silently.
    assert uwh.on_turn_failed(runner, WALL, _event("queued"), KEY, "raw failure") == ""
    held = runner._usage_wall_holds.get(KEY).events
    assert [e.text for e in held] == ["we back?", "hello?", "anyone?", "queued"]
    runner._usage_wall_holds.get(KEY).task.cancel()


async def test_throttle_and_commands_pass_through_untouched():
    runner, _adapter, _clock = _setup()
    assert uwh.on_turn_failed(runner, THROTTLE, _event("hi"), KEY, "raw failure") == "raw failure"
    assert runner._usage_wall_holds.get(KEY) is None
    assert uwh.intercept(runner, _event("hi"), KEY) is False
    uwh.on_turn_failed(runner, WALL, _event("hi"), KEY, "raw failure")
    assert uwh.intercept(runner, _event("/new"), KEY) is False  # control commands never wait
    runner._usage_wall_holds.get(KEY).task.cancel()


async def test_replay_runs_held_messages_in_order_when_a_login_frees_up():
    runner, adapter, clock = _setup()
    uwh.on_turn_failed(runner, WALL, _event("one"), KEY, "raw failure")
    uwh.intercept(runner, _event("two"), KEY)
    uwh.intercept(runner, _event("three"), KEY)
    st = runner._usage_wall_holds.get(KEY)
    await st.task
    assert [text for text, _ in adapter.ran] == ["one", "two", "three"]
    assert all(outcome == "ok" for _, outcome in adapter.ran)
    assert runner._usage_wall_holds.get(KEY) is None
    assert clock.sleeps[0] == uwh.RETRY_INTERVAL_SECONDS
    assert adapter.sent == []


async def test_a_retry_that_walls_again_is_silent_and_keeps_the_order():
    runner, adapter, clock = _setup(script=["wall", "ok", "ok"])
    uwh.on_turn_failed(runner, WALL, _event("one"), KEY, "raw failure")
    uwh.intercept(runner, _event("two"), KEY)
    await runner._usage_wall_holds.get(KEY).task
    assert adapter.ran == [("one", "wall"), ("one", "ok"), ("two", "ok")]
    assert clock.sleeps[:2] == [uwh.RETRY_INTERVAL_SECONDS, uwh.RETRY_INTERVAL_SECONDS]
    assert adapter.sent == []  # no second notice for the re-wall


async def test_a_retry_is_also_scheduled_at_reset_plus_margin():
    runner, _adapter, clock = _setup(start=RESET - 100)
    uwh.on_turn_failed(runner, WALL, _event("one"), KEY, "raw failure")
    await runner._usage_wall_holds.get(KEY).task
    assert clock.sleeps[0] == 100 + uwh.RESET_MARGIN_SECONDS


async def test_gives_up_after_24_hours_with_one_line():
    runner, adapter, clock = _setup(script=["wall"] * 1000)
    uwh.on_turn_failed(runner, WALL, _event("one"), KEY, "raw failure")
    uwh.intercept(runner, _event("two"), KEY)
    await runner._usage_wall_holds.get(KEY).task
    assert adapter.sent == ["Still out of Claude after 24 hours, so your 2 held messages were not run. "
                            "Send again when you're ready."]
    assert clock.t - NOW >= uwh.GIVE_UP_SECONDS
    assert runner._usage_wall_holds.get(KEY) is None
