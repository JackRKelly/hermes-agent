"""A stuck holder of the session-store lock can no longer freeze the gateway loop, and says who it is.

Context: on Dec 30 the loop sat in ``SessionStore.lookup_by_session_key`` waiting for
``SessionStore._lock`` with no limit until the watchdog ended the process; faulthandler's 100-thread
cap hid both the loop and the holder. ``HolderLock`` bounds an on-loop wait, records its holder, and
the watchdog, dump and lag monitor use that record.
"""
import asyncio
import logging
import threading
from unittest.mock import patch

import pytest

from gateway import holder_lock, shutdown_watchdog
from gateway.config import GatewayConfig
from gateway.holder_lock import HolderLock, LoopLockTimeout
from gateway.session import SessionStore
from tests.waiting import async_wait_until, wait_until


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _hold_the_store_lock(lock, held, release):
    # Named so the holder's stack is recognisable in the log and the dump.
    with lock:
        held.set()
        release.wait(30)


def _start_holder(lock):
    held, release = threading.Event(), threading.Event()
    thread = threading.Thread(target=_hold_the_store_lock, args=(lock, held, release), name="store-holder",
                              daemon=True)
    thread.start()
    assert held.wait(10)
    return thread, release


def test_it_is_a_non_reentrant_lock_that_records_its_holder():
    lock = HolderLock("test lock")
    assert lock.owner() is None and not lock.locked()
    assert lock.acquire() is True
    owner = lock.owner()
    assert owner.thread_id == threading.get_ident() and lock.locked()
    assert lock.acquire(blocking=False) is False  # not reentrant
    assert lock.acquire(timeout=0.05) is False
    lock.release()
    assert lock.owner() is None and not lock.locked()
    with lock:
        assert lock.owner() is not None
    assert lock.owner() is None


def test_an_off_loop_caller_waits_without_a_limit(monkeypatch):
    monkeypatch.setattr(holder_lock, "LOOP_WAIT_LIMIT_S", 0.2)
    lock = HolderLock("test lock")
    thread, release = _start_holder(lock)
    got = threading.Event()

    def waiter():
        with lock:
            got.set()
    threading.Thread(target=waiter, daemon=True).start()
    assert not got.wait(0.6)  # well past the on-loop limit, still waiting
    release.set()
    assert got.wait(10)
    thread.join(10)


@pytest.mark.asyncio
async def test_an_on_loop_with_under_a_held_lock_raises_within_the_limit_and_names_the_holder(monkeypatch, caplog):
    monkeypatch.setattr(holder_lock, "LOOP_WAIT_LIMIT_S", 0.3)
    caplog.set_level(logging.ERROR, logger="gateway.holder_lock")
    lock = HolderLock("SessionStore._lock")
    thread, release = _start_holder(lock)
    try:
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(LoopLockTimeout) as raised:
            with lock:
                pytest.fail("the lock was held by another thread")
        assert isinstance(raised.value, TimeoutError)
        assert loop.time() - started < 5
        assert lock.owner().thread_id == thread.ident  # the failed wait did not take over the record
        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert "_hold_the_store_lock" in logged and "store-holder" in logged
    finally:
        release.set()
        thread.join(10)


@pytest.mark.asyncio
async def test_a_direct_on_loop_lookup_under_a_held_store_lock_raises_and_the_store_recovers(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(holder_lock, "LOOP_WAIT_LIMIT_S", 0.3)
    caplog.set_level(logging.ERROR, logger="gateway.holder_lock")
    with patch("gateway.session.SessionStore._ensure_loaded"):
        store = SessionStore(sessions_dir=tmp_path, config=GatewayConfig())
    store._loaded = True
    thread, release = _start_holder(store._lock)
    try:
        with pytest.raises(LoopLockTimeout):
            store.lookup_by_session_key("agent:main:telegram:dm:1")
        assert "_hold_the_store_lock" in "\n".join(r.getMessage() for r in caplog.records)
    finally:
        release.set()
        thread.join(10)
    assert store.lookup_by_session_key("agent:main:telegram:dm:1") is None  # released: works again


@pytest.mark.asyncio
async def test_the_async_store_waits_on_a_worker_so_the_loop_keeps_ticking(tmp_path):
    from gateway.session import AsyncSessionStore
    with patch("gateway.session.SessionStore._ensure_loaded"):
        store = SessionStore(sessions_dir=tmp_path, config=GatewayConfig())
    store._loaded = True
    thread, release = _start_holder(store._lock)
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0)
    tick_task = asyncio.ensure_future(ticker())
    lookup = asyncio.ensure_future(AsyncSessionStore(store).lookup_by_session_key("agent:main:telegram:dm:1"))
    try:
        await async_wait_until(lambda: ticks >= 10, what="the loop still ticking")
        assert not lookup.done()
        release.set()
        assert await asyncio.wait_for(lookup, 10) is None
    finally:
        release.set()
        tick_task.cancel()
        thread.join(10)


def test_the_dump_with_130_threads_names_the_loop_and_the_holder(tmp_path):
    lock = HolderLock("SessionStore._lock")
    stop = threading.Event()
    parked = [threading.Thread(target=stop.wait, args=(60,), name=f"parked-{i}", daemon=True) for i in range(130)]
    for t in parked:
        t.start()
    loop = asyncio.new_event_loop()
    loop_ready = threading.Event()

    def run_loop():  # NOT the main thread: the report must not assume it is
        asyncio.set_event_loop(loop)
        loop.call_soon(loop_ready.set)
        loop.run_forever()
    loop_thread = threading.Thread(target=run_loop, name="the-loop-thread", daemon=True)
    loop_thread.start()
    assert loop_ready.wait(10)
    holder, release = _start_holder(lock)
    try:
        dump = tmp_path / "dump.log"
        shutdown_watchdog._write_watchdog_dump(
            dump, delay_s=120, snapshot=None, event="store_lock_watchdog_fired",
            loop_thread_id=shutdown_watchdog._loop_thread_id(loop))
        text = dump.read_text()
        report = text.split("--- faulthandler dump")[0]
        assert report.index("the-loop-thread") < report.index("store-holder") < report.index("parked-0")
        assert "EVENT LOOP THREAD" in report and "HOLDER of SessionStore._lock, held" in report
        assert "_hold_the_store_lock" in report
        for i in range(130):
            assert f"parked-{i} " in report
        assert text.index("--- thread report") < text.index("--- faulthandler dump")
        assert "--- end dump ---" in text  # the fallback part is still written
    finally:
        release.set()
        stop.set()
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(10)
        holder.join(10)
        loop.close()


def test_a_failing_thread_report_never_stops_the_dump(tmp_path, monkeypatch):
    monkeypatch.setattr(shutdown_watchdog.sys, "_current_frames", lambda: 1 / 0)
    dump = tmp_path / "dump.log"
    shutdown_watchdog._write_watchdog_dump(dump, delay_s=1, snapshot=None)
    assert "thread report failed" in dump.read_text() and "--- end dump ---" in dump.read_text()


def _exit_check(clock, lock, exits, **extra):
    return shutdown_watchdog.exit_if_store_lock_stuck(
        limit_s=120.0, exit_code=75, clock=clock, locks=lambda: [lock], exit_fn=exits.append, **extra)


@pytest.fixture()
def quiet_exit(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    marks = []
    monkeypatch.setattr(shutdown_watchdog, "_mark_exited_quietly", lambda code, reason: marks.append((code, reason)))
    return marks


def test_the_same_acquisition_held_past_the_limit_writes_the_dump_and_exits(quiet_exit, tmp_path):
    clock = _Clock()
    lock, exits = HolderLock("SessionStore._lock", clock=clock), []
    with lock:
        clock.now += 119
        assert _exit_check(clock, lock, exits) is False and exits == []
        clock.now += 1
        assert _exit_check(clock, lock, exits, loop_thread_id=threading.get_ident()) is True
    assert exits == [75] and quiet_exit == [(75, "store_lock_watchdog")]
    text = shutdown_watchdog.get_shutdown_watchdog_dump_path().read_text()
    assert "store_lock_watchdog_fired" in text and "HOLDER of SessionStore._lock" in text


def test_many_short_acquisitions_never_trigger_the_exit(quiet_exit):
    clock = _Clock()
    lock, exits = HolderLock("SessionStore._lock", clock=clock), []
    for _ in range(1000):  # 1000 holds of a second each: far more than 120 s in total, none of them long
        with lock:
            clock.now += 1
        assert _exit_check(clock, lock, exits) is False
    assert exits == []
    with lock:  # a new acquisition starts its own count
        assert _exit_check(clock, lock, exits) is False


def test_a_stop_before_the_exit_wins(quiet_exit):
    clock = _Clock()
    lock, exits, stopped = HolderLock("SessionStore._lock", clock=clock), [], threading.Event()
    with lock:
        clock.now += 500
        stopped.set()
        assert _exit_check(clock, lock, exits, stopped=stopped) is False
    assert exits == []


def test_the_liveness_watchdog_thread_checks_the_holder(quiet_exit, monkeypatch):
    exits = []
    monkeypatch.setattr(shutdown_watchdog, "_hard_exit", exits.append)
    lock = HolderLock("SessionStore._lock")
    loop = asyncio.new_event_loop()
    thread, release = _start_holder(lock)
    handle = None
    try:
        handle = shutdown_watchdog.start_loop_liveness_watchdog(
            loop, probe_interval=0.05, probe_timeout=0.05, store_lock_stuck_s=0.2, exit_code=75)
        wait_until(lambda: exits, what="the watchdog exiting for the stuck holder")
        assert exits[0] == 75
        # A frozen loop also exits 75 (loop_liveness_watchdog); only the holder check names this reason.
        assert quiet_exit == [(75, "store_lock_watchdog")]
    finally:
        if handle is not None:
            handle.stop()
        release.set()
        thread.join(10)
        loop.close()


def test_the_lag_monitor_logs_a_long_stall_again_at_15_and_60_seconds_with_the_holder(caplog):
    from gateway.loop_lag_monitor import LoopLagMonitor
    caplog.set_level(logging.WARNING, logger="gateway.loop_lag_monitor")
    lock = HolderLock("SessionStore._lock")
    holder, release_holder = _start_holder(lock)
    loop = asyncio.new_event_loop()
    started = threading.Event()
    monitor = LoopLagMonitor(loop, interval=1.0, threshold=2.0)  # never started: no timer, no off-loop half

    def run():
        asyncio.set_event_loop(loop)

        async def main():
            monitor.loop_thread = threading.get_ident()
            started.set()
            with lock:  # parks the loop thread; the on-loop limit is lifted below so only the monitor reacts
                pass
        loop.run_until_complete(main())
    with patch.object(holder_lock, "LOOP_WAIT_LIMIT_S", 600):
        loop_thread = threading.Thread(target=run, name="blocked-loop", daemon=True)
        loop_thread.start()
        assert started.wait(10)
        wait_until(lambda: holder_lock.lock_waited_on(monitor.loop_thread) is lock, what="the loop waiting")
        monitor.beat = 0.0
        with patch.object(loop, "is_running", return_value=True):
            monitor.check(4.0)    # late 3 s: the first report
            monitor.check(5.0)    # same stall: no new line
            monitor.check(17.0)   # late 16 s: the 15 s mark
            monitor.check(18.0)
            monitor.check(62.0)   # late 61 s: the 60 s mark
            monitor.check(63.0)
        release_holder.set()
        loop_thread.join(10)
        holder.join(10)
    messages = [r.getMessage() for r in caplog.records]
    assert len([m for m in messages if "blocked for" in m]) == 1
    again = [m for m in messages if "still blocked after" in m]
    assert len(again) == 2 and "after 16.0s" in again[0] and "after 61.0s" in again[1]
    assert all("_hold_the_store_lock" in m and "SessionStore._lock held by store-holder" in m for m in again)
    loop.close()
