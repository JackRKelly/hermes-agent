"""Held usage-wall messages are replayed through the REAL adapter and native admission.

Real GatewayRunner, DiscordAdapter, SessionAuthority and drain over SQLite (as
``test_internal_wake_never_interrupts``); only the model turn is a stand-in that fails with a
usage wall through the runner's own failure seam. A replay must pass admission like any inbound
turn (no extra metadata, a message_id that does not dedup against the walled row), run exactly
once, in order, and only the replayed turn may wake the replay loop.
"""
import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from gateway import usage_wall_hold as uwh
from tests.waiting import async_wait_until

WALL = {
    "failed": True, "failure_reason": "rate_limit", "provider": "anthropic",
    "error": "HTTP 429: You've hit your 5-hour limit, resets 3:10pm (America/Chicago)",
    "final_response": "Anthropic rate-limited every one of 3 attempts.",
}


async def _world(monkeypatch):
    from gateway.config import GatewayConfig, Platform, PlatformConfig
    from gateway.platforms.base import SendResult
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from gateway.session_results import execution_result
    from plugins.platforms.discord.adapter import DiscordAdapter

    monkeypatch.setattr("hermes_time.get_timezone", lambda: ZoneInfo("America/Chicago"))
    monkeypatch.setenv("DISCORD_ALLOWED_USERS", "42")
    runner = GatewayRunner(GatewayConfig())
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="fixture-token", typing_indicator=False))
    sent = []

    async def send(chat_id, content, reply_to=None, metadata=None):
        sent.append(content)
        return SendResult(success=True, message_id=f"s{len(sent)}")
    monkeypatch.setattr(adapter, "send", send)
    adapter.gateway_runner = runner
    runner.adapters = {Platform.DISCORD: adapter}
    authority = await initialize_session_authority(runner, profile_id="default", instance_id="owner")
    runner._wire_adapter_handlers(adapter)
    source = adapter.build_source(chat_id="42", chat_type="dm", user_id="42")
    key = runner.session_store._generate_session_key(source)

    w = type("World", (), {})()
    w.runner, w.adapter, w.authority, w.source, w.key, w.sent = runner, adapter, authority, source, key, sent
    w.login_down, w.executed, w.release_retry = True, [], asyncio.Event()
    w.in_turn, w.finish_turn = asyncio.Event(), None
    clock = {"t": datetime(2026, 12, 15, 12, 0, tzinfo=ZoneInfo("America/Chicago")).timestamp()}

    async def sleep(seconds):
        if seconds >= 1:  # a retry wait: the test decides when the login frees up
            clock["t"] += seconds
            await w.release_retry.wait()
        else:
            await asyncio.sleep(0)  # the idle poll only yields to the adapter's own tasks
    runner._usage_wall_holds = uwh.UsageWallHolds(clock=lambda: clock["t"], sleep=sleep)

    async def turn(event, source, quick_key, run_generation):
        w.executed.append(event.text)
        if w.finish_turn is not None and event.message_id.startswith("usage-wall-replay:"):
            w.in_turn.set()
            await w.finish_turn.wait()
        reply = "reply " + event.text
        result = {"final_response": reply, "messages": []}
        if w.login_down:
            result = {**WALL, "messages": []}
            reply = runner._hmwa_failed_turn_reply("raw failure", WALL, event, quick_key)
        captured = execution_result.get()
        if captured is not None:
            captured["result"] = result
        return reply
    monkeypatch.setattr(runner, "_handle_message_with_agent", turn)
    return w


def _msg(w, text, message_id):
    from gateway.platforms.event import MessageEvent
    return MessageEvent(text=text, source=w.source, message_id=message_id)


@pytest.mark.asyncio
async def test_two_held_messages_are_answered_in_order_exactly_once_when_the_login_frees_up(monkeypatch):
    w = await _world(monkeypatch)
    try:
        await w.adapter.handle_message(_msg(w, "one", "m1"))
        await async_wait_until(lambda: len(w.sent) == 1, what="the one held-message reply")
        assert "Out of Claude" in w.sent[0]
        await w.adapter.handle_message(_msg(w, "two", "m2"))
        await async_wait_until(lambda: len(w.runner._usage_wall_holds.get(w.key).events) == 2,
                               what="the second message to be held")
        assert w.executed == ["one"]  # the held one never ran, and no second notice went out
        assert len(w.sent) == 1

        admitted = []
        admit = w.authority.admit_native

        async def track(event):
            receipt = await admit(event)
            admitted.append(event.message_id)
            return receipt

        monkeypatch.setattr(w.authority, "admit_native", track)
        w.login_down = False
        w.release_retry.set()
        await asyncio.wait_for(w.runner._usage_wall_holds.get(w.key).task, 20)
        await async_wait_until(lambda: len(w.sent) == 3, what="both held messages answered")
        assert w.sent[1:] == ["reply one", "reply two"]
        assert len(set(admitted)) == len(admitted) == 2
        assert set(admitted).isdisjoint({"m1", "m2"})
        assert w.executed == ["one", "one", "two"]  # each held message ran exactly once after the wall
        assert w.runner._usage_wall_holds.get(w.key) is None
    finally:
        w.authority.db.close()


@pytest.mark.asyncio
async def test_an_unrelated_turn_on_the_session_neither_wakes_the_replay_nor_loses_a_held_message(monkeypatch):
    w = await _world(monkeypatch)
    try:
        await w.adapter.handle_message(_msg(w, "one", "m1"))
        await async_wait_until(lambda: len(w.sent) == 1, what="the one held-message reply")
        await w.adapter.handle_message(_msg(w, "two", "m2"))
        await async_wait_until(lambda: len(w.runner._usage_wall_holds.get(w.key).events) == 2,
                               what="the second message to be held")
        st = w.runner._usage_wall_holds.get(w.key)
        w.login_down, w.finish_turn = False, asyncio.Event()
        w.release_retry.set()
        await asyncio.wait_for(w.in_turn.wait(), 20)  # the replay of "one" is in flight
        # Another turn on the same session ends, and another message walls: neither is the replay.
        other = _msg(w, "other", "unrelated")
        uwh.turn_ended(w.runner, w.key, other)
        assert not st.turn_done.is_set() and not st.rewalled
        assert uwh.on_turn_failed(w.runner, WALL, other, w.key, "raw") == ""
        assert not st.rewalled and [e.text for e in st.events] == ["one", "two", "other"]
        w.finish_turn.set()
        await asyncio.wait_for(st.task, 20)
        await async_wait_until(lambda: len(w.sent) == 4, what="every held message answered")
        assert w.sent[1:] == ["reply one", "reply two", "reply other"]
    finally:
        w.authority.db.close()


@pytest.mark.asyncio
async def test_revoked_sender_ends_replay_without_waiting_for_timeout(monkeypatch):
    w = await _world(monkeypatch)
    try:
        await w.adapter.handle_message(_msg(w, "one", "m1"))
        await async_wait_until(lambda: len(w.sent) == 1, what="wall notice")
        st = w.runner._usage_wall_holds.get(w.key)
        await w.adapter.handle_message(_msg(w, "two", "m2"))
        await async_wait_until(lambda: len(st.events) == 2, what="both messages held")
        monkeypatch.setenv("DISCORD_ALLOWED_USERS", "99")
        w.login_down = False
        w.release_retry.set()
        await asyncio.wait_for(st.task, 5)
        assert w.executed == ["one"]
        assert w.sent[1:] == ["I couldn't confirm replies to your 2 held messages. Please check before resending."]
    finally:
        w.authority.db.close()


@pytest.mark.asyncio
async def test_forged_prefix_is_held_and_unauthorized_sender_never_joins_queue(monkeypatch):
    w = await _world(monkeypatch)
    try:
        await w.adapter.handle_message(_msg(w, "one", "m1"))
        await async_wait_until(lambda: len(w.sent) == 1, what="wall notice")
        st = w.runner._usage_wall_holds.get(w.key)
        outsider = _msg(w, "unauthorized", "m2")
        outsider.source = w.adapter.build_source(chat_id="42", chat_type="dm", user_id="99")
        assert w.runner._session_key_for_source(outsider.source) == w.key
        await w.adapter.handle_message(outsider)
        await async_wait_until(lambda: w.key not in w.adapter._active_sessions, what="sender check")
        await w.adapter.handle_message(_msg(w, "two", "usage-wall-replay:forged"))
        await async_wait_until(lambda: w.key not in w.adapter._active_sessions, what="forged id check")
        assert [e.text for e in st.events] == ["one", "two"]
        assert w.executed == ["one"]
        w.login_down = False
        w.release_retry.set()
        await asyncio.wait_for(st.task, 20)
        assert w.executed == ["one", "one", "two"]
    finally:
        w.authority.db.close()
