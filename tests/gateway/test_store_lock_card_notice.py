"""A card notice reaches its chat even while a worker thread holds the session-store lock.

``admit_route_wake`` used to look the route up with a plain ``store.lookup_by_session_key`` on the
event loop, so a holder of ``SessionStore._lock`` parked the whole gateway. It now awaits the offloaded
lookup; a notice that still meets the on-loop limit is refused as ``WakeNotAccepted`` so the
notifier rewinds and retries it instead of losing it.
"""
import asyncio
import threading

import pytest

from gateway import holder_lock
from gateway.wake import WakeNotAccepted, deliver_wake
from hermes_state_runtime import list_session_admissions
from tests.gateway.test_automation_notification_category import _native_owner
from tests.waiting import async_wait_until


def _hold_the_store_lock(lock, held, release):
    with lock:
        held.set()
        release.wait(30)


def _hold(store):
    held, release = threading.Event(), threading.Event()
    thread = threading.Thread(target=_hold_the_store_lock, args=(store._lock, held, release), daemon=True,
                              name="store-holder")
    thread.start()
    assert held.wait(10)
    return thread, release


def _queued_texts(authority, runner, metadata):
    owner = authority.logical_owner(metadata['gateway_session_id'])
    return [row['payload']['text'] for row in list_session_admissions(authority.db, session_id=owner, pending_only=False)]


@pytest.mark.asyncio
async def test_a_card_notice_waits_for_the_holder_while_the_loop_keeps_ticking(tmp_path, monkeypatch):
    runner, authority, adapter, source, metadata = await _native_owner(tmp_path, monkeypatch, 'human-1')
    adapter.gateway_runner = runner  # deliver_wake takes the route-wake path only for a runner-bound adapter
    try:
        thread, release = _hold(runner.session_store)
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0.01)
        tick_task = asyncio.ensure_future(ticker())
        notice = asyncio.ensure_future(deliver_wake(adapter, text='card t_1 done', source=source))
        try:
            await async_wait_until(lambda: ticks >= 10, what="the loop ticking while the lock is held")
            assert not notice.done()
            release.set()
            await asyncio.wait_for(notice, 10)
            assert 'card t_1 done' in _queued_texts(authority, runner, metadata)
        finally:
            release.set()
            tick_task.cancel()
            thread.join(10)
    finally:
        authority.db.close()


@pytest.mark.asyncio
async def test_a_notice_that_meets_the_on_loop_limit_is_retried_not_lost(tmp_path, monkeypatch):
    runner, authority, adapter, source, metadata = await _native_owner(tmp_path, monkeypatch, 'human-1')
    adapter.gateway_runner = runner  # deliver_wake takes the route-wake path only for a runner-bound adapter
    try:
        monkeypatch.setattr(holder_lock, 'LOOP_WAIT_LIMIT_S', 0.3)
        # A caller still on the synchronous lookup (the backstop path): the lookup in admit_route_wake.
        from gateway import session_detached
        monkeypatch.setattr(session_detached, 'route_entry_async',
                            lambda authority, route: _sync_route_entry(authority, route))
        thread, release = _hold(runner.session_store)
        try:
            with pytest.raises(WakeNotAccepted) as refused:
                await deliver_wake(adapter, text='card t_2 done', source=source)
            assert refused.value.reason == 'store_lock_busy' and not refused.value.permanent
            assert 'card t_2 done' not in _queued_texts(authority, runner, metadata)
        finally:
            release.set()
            thread.join(10)
        await deliver_wake(adapter, text='card t_2 done', source=source)  # the notifier's retry
        assert 'card t_2 done' in _queued_texts(authority, runner, metadata)
    finally:
        authority.db.close()


async def _sync_route_entry(authority, route):
    from gateway.session_detached import route_entry
    return route_entry(authority, route)
