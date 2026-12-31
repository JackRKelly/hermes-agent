"""A committed reset or compress must project even while a worker holds ``SessionStore._lock``.

The receipt is committed before the projection runs on the loop. A 5 s ``LoopLockTimeout`` there
would leave the route on the old session and drop ``session.updated``, so the projection takes the
store lock in a worker thread.
"""
import asyncio
import logging
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from gateway import holder_lock
from gateway.config import GatewayConfig
from gateway.session import SessionStore
from gateway.session_contract import SessionRef
from tests.gateway.test_holder_lock import _start_holder
from tests.waiting import async_wait_until


class _Entry:
    session_key = "agent:main:local:route"

    @classmethod
    def from_dict(cls, data):
        entry = cls()
        entry.session_id = data["session_id"]
        return entry


def _authority(store, published, monkeypatch):
    import gateway.session as session_module
    import gateway.session_local_mcp as mcp
    import gateway.session_local_recovery as recovery
    import hermes_state_local

    def restore(authority, sid):
        with store._lock:  # what the real restore does on a cold or stale route
            store._entries["restored"] = sid

    monkeypatch.setattr(recovery, "restore_local_session", restore)
    monkeypatch.setattr(session_module, "SessionEntry", _Entry)
    monkeypatch.setattr(hermes_state_local, "local_receipt", lambda db, sid: {"entry": {"session_id": "new"}})
    monkeypatch.setattr(mcp, "announce_tools_changed", lambda *_a: None)
    live = SimpleNamespace(
        route="route", source="source", compression_count=3,
        event_stream=SimpleNamespace(publish=lambda sid, payload, *, event_type: published.append(event_type)))
    return SimpleNamespace(
        sessions={"sid": live}, db=SimpleNamespace(get_session=lambda sid: {"runtime_generation": 1}),
        runner=SimpleNamespace(session_store=store, _evict_cached_agent=lambda route: None)), live


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["reset", "compress"])
async def test_a_committed_boundary_projects_while_a_worker_holds_the_store_lock(
        tmp_path, monkeypatch, caplog, operation):
    from gateway.session_mutations import _project_result
    monkeypatch.setattr(holder_lock, "LOOP_WAIT_LIMIT_S", 0.3)
    caplog.set_level(logging.ERROR, logger="gateway.holder_lock")
    with patch("gateway.session.SessionStore._ensure_loaded"):
        store = SessionStore(sessions_dir=tmp_path, config=GatewayConfig())
    store._loaded = True
    published = []
    authority, live = _authority(store, published, monkeypatch)
    thread, release = _start_holder(store._lock)
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0)
    tick_task = asyncio.ensure_future(ticker())
    projection = asyncio.ensure_future(_project_result(
        authority, SessionRef("profile", "sid"), live, {"operation": operation},
        {"execution_generation": 1}, None, applied=True))
    try:
        # Longer than the 0.3 s on-loop limit: a loop-side lock take would have raised by now.
        await async_wait_until(lambda: ticks >= 10, what="the loop still ticking")
        started = time.monotonic()
        await async_wait_until(lambda: time.monotonic() - started > 0.5, what="past the on-loop limit")
        assert not projection.done() and published == []
        release.set()
        await asyncio.wait_for(projection, 10)
    finally:
        release.set()
        tick_task.cancel()
        thread.join(10)
    assert store._entries["restored"] == "sid"
    assert store._entries[_Entry.session_key].session_id == "new"
    assert published == ["session.updated"]  # after the route moved
    assert not [r for r in caplog.records if "LoopLockTimeout" in r.getMessage()]
