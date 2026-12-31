"""An unclosed SessionDB freed by the garbage collector never closes itself on the collecting thread.

Regression for the Dec 30 gateway freeze investigation: ``SessionDB.__del__`` called ``close()``, which
ends in ``_PathReadBudget.unregister()`` and takes ``_PathReadBudget._lock``, a plain lock shared by
every handle on the file. A collection that fired while the SAME thread was inside that lock
(``register``, ``reclaim_idle``) made it wait for itself, and every thread that needed the lock after
it hung too. ``__del__`` now only hands the handle to ``hermes_state_reaper``, whose thread closes it.
"""
import gc
import threading

import pytest

import hermes_state_reaper
from hermes_state import SessionDB
from tests.waiting import wait_until


class _CollectInsideLock:
    """Takes the real lock, then forces a collection while holding it: the exact moment the
    garbage collector can free an abandoned handle on this thread."""

    def __init__(self, real):
        self._real = real

    def __enter__(self):
        self._real.acquire()
        gc.collect()
        return self

    def __exit__(self, *exc_info):
        self._real.release()


@pytest.fixture()
def closed(monkeypatch):
    """Markers of every handle ``close()`` ran on (the abandoned one carries ``_marker``)."""
    seen: list[str] = []
    real_close = SessionDB.close

    def recording_close(self):
        seen.append(getattr(self, "_marker", "kept"))
        return real_close(self)
    monkeypatch.setattr(SessionDB, "close", recording_close)
    return seen


def _abandon_unclosed_handle(path) -> None:
    """Leave an unclosed handle only the cycle collector can free."""
    db = SessionDB(db_path=path)
    db._marker = "abandoned"
    db._cycle = db


def _run_bounded(fn) -> bool:
    """True when ``fn`` returned within the bound (a self-deadlock never does)."""
    done = threading.Event()
    threading.Thread(target=lambda: (fn(), done.set()), daemon=True, name="bounded-call").start()
    return done.wait(10)


def test_collection_inside_reclaim_idle_returns_and_the_handle_is_closed_soon_after(tmp_path, closed):
    keeper = SessionDB(db_path=tmp_path / "state.db")
    try:
        budget = keeper._read_budget
        budget._lock = _CollectInsideLock(budget._lock)
        _abandon_unclosed_handle(tmp_path / "state.db")
        assert _run_bounded(budget.reclaim_idle), "reclaim_idle waited for a lock its own thread held"
        wait_until(lambda: "abandoned" in closed, what="the reaper closing the abandoned handle")
    finally:
        budget._lock = threading.Lock()  # a regression leaves the wrapped one held forever: fail, don't hang
        keeper.close()


def test_collection_inside_register_returns_and_the_handle_is_closed_soon_after(tmp_path, closed):
    keeper = SessionDB(db_path=tmp_path / "state.db")
    opened: list[SessionDB] = []
    try:
        budget = keeper._read_budget
        budget._lock = _CollectInsideLock(budget._lock)
        _abandon_unclosed_handle(tmp_path / "state.db")
        # Constructing a peer on the same file registers it under the budget lock.
        assert _run_bounded(lambda: opened.append(SessionDB(db_path=tmp_path / "state.db"))), \
            "register waited for a lock its own thread held"
        wait_until(lambda: "abandoned" in closed, what="the reaper closing the abandoned handle")
    finally:
        budget._lock = threading.Lock()  # see the test above
        for db in opened:
            db.close()
        keeper.close()


def test_del_closes_on_the_reaper_thread_not_the_dropping_one(tmp_path, monkeypatch):
    close_threads: list[str] = []
    real_close = SessionDB.close

    def recording_close(self):
        if getattr(self, "_marker", None) == "dropped":
            close_threads.append(threading.current_thread().name)
        return real_close(self)
    monkeypatch.setattr(SessionDB, "close", recording_close)
    db = SessionDB(db_path=tmp_path / "state.db")
    db._marker = "dropped"
    del db  # refcount zero: __del__ runs right here
    wait_until(lambda: close_threads, what="the reaper closing the dropped handle")
    assert close_threads == ["session-db-reaper"]


def test_abandon_is_silent_when_the_queue_is_gone(monkeypatch):
    class Broken:
        def put(self, item):
            raise RuntimeError("module teardown")
    monkeypatch.setattr(hermes_state_reaper, "_abandoned", Broken())
    hermes_state_reaper.abandon(object())  # must not raise


def test_abandon_does_nothing_at_interpreter_shutdown(monkeypatch):
    seen = []

    class Recorder:
        def put(self, item):
            seen.append(item)
    monkeypatch.setattr(hermes_state_reaper, "_abandoned", Recorder())
    monkeypatch.setattr("sys.is_finalizing", lambda: True)
    hermes_state_reaper.abandon(object())
    assert seen == []
