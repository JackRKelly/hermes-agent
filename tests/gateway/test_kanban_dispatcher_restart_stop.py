"""The embedded dispatcher claims no card once the gateway is restarting or stopping.

Regression for the Dec 23/26/29/30 restarts: a draining gateway admits no worker, yet its
dispatcher kept starting cards for the up to 120 s it waits. Each worker then waited out the next
gateway's startup, gave up and was booked as a crash. Dec 26 shows both seams: one card was claimed
before the request and spawned after it (nothing can catch that), the next was claimed by the same
tick after the request (a check only between ticks misses it).
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway import kanban_watchers as kw
from gateway import kanban_watchers_dispatcher as kwd
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.config import get_config_path, load_config


@pytest.fixture
def home(tmp_path, monkeypatch):
    hermes_home = tmp_path / ".hermes"
    profile = hermes_home / "profiles" / "alpha"
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text("{}\n", encoding="utf-8")
    cfg_path = hermes_home / "config.yaml"
    cfg_path.write_text("kanban:\n  max_in_progress: 10\n  max_in_progress_per_profile: 10\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return hermes_home


@pytest.fixture
def spawned(monkeypatch):
    """Real ``dispatch_once`` with a fake spawner; the list holds every card it was asked to start."""
    real = kbd.dispatch_once
    started: list[str] = []

    def fake_spawn(task, workspace, board=None):
        started.append(task.id)
        return os.getpid()

    monkeypatch.setattr(kbd, "dispatch_once", lambda conn, **kw_: real(conn, spawn_fn=fake_spawn, **kw_))
    return started


def _cards(n: int) -> list[str]:
    with kbc.connect_closing() as conn:
        return [kb.create_task(conn, title=f"c{i}", assignee="alpha") for i in range(n)]


def _state() -> dict[str, tuple]:
    with kbc.connect_closing() as conn:
        return {
            row["id"]: (row["status"], row["consecutive_failures"],
                        conn.execute("SELECT COUNT(*) FROM task_events WHERE task_id = ?", (row["id"],)).fetchone()[0])
            for row in conn.execute("SELECT id, status, consecutive_failures FROM tasks")
        }


def _dispatcher(runner_stopping=None) -> kwd._KanbanDispatcher:
    kanban_cfg = load_config().get("kanban", {})
    settings = kwd._resolve_dispatcher_settings(kanban_cfg, kb)
    return kwd._KanbanDispatcher(kb, settings, boot_kanban_cfg=kanban_cfg, config_path=get_config_path(),
                                 runner_stopping=runner_stopping)


class _Runner(kw.GatewayKanbanWatchersMixin):
    """The watcher mixin on a stub runner that runs ``ticks`` loop iterations."""

    def __init__(self, ticks, flags):
        self._running = True
        self._restart_requested = self._draining = False
        self._kanban_dispatcher_lock_handle = None
        self.__dict__.update(flags)
        self._ticks = ticks  # per tick: the flag overrides in force when that tick begins
        self.tick_no = 0

    def _kanban_dispatcher_boot(self):
        return (lambda: {"kanban": {"auto_decompose": True}}), kb, load_config().get("kanban", {})

    async def _sleep_between_ticks(self, interval):
        self.tick_no += 1
        if self.tick_no >= len(self._ticks):
            self._running = False
            return
        self.__dict__.update(self._ticks[self.tick_no])


def _run_watcher(monkeypatch, ticks, auto_decompose_calls=None):
    runner = _Runner(ticks, ticks[0])

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(kw.asyncio, "sleep", _no_sleep)
    if auto_decompose_calls is not None:
        monkeypatch.setattr(kwd._KanbanDispatcher, "auto_decompose_tick",
                            lambda self, per_tick: auto_decompose_calls.append(per_tick) or 0)
    asyncio.run(asyncio.wait_for(runner._kanban_dispatcher_watcher(), timeout=60))
    return runner


STOPS = [{"_restart_requested": True}, {"_draining": True}]
GO = {"_restart_requested": False, "_draining": False}


@pytest.mark.parametrize("stop", STOPS, ids=["restart", "plain_stop"])
def test_a_tick_while_stopping_claims_nothing_and_the_next_one_claims_again(home, spawned, monkeypatch, stop):
    ids = _cards(3)
    before = _state()
    _run_watcher(monkeypatch, [{**GO, **stop}, {**GO, **stop}])
    assert spawned == [] and _state() == before, "a held card stays exactly as it was: no event, no status change"

    _run_watcher(monkeypatch, [{**GO, **stop}, GO])
    assert sorted(spawned) == sorted(ids)


@pytest.mark.parametrize("stop", STOPS, ids=["restart", "plain_stop"])
def test_auto_decompose_does_not_run_while_stopping(home, spawned, monkeypatch, stop):
    _cards(1)
    calls: list[int] = []
    _run_watcher(monkeypatch, [{**GO, **stop}], auto_decompose_calls=calls)
    assert calls == []
    _run_watcher(monkeypatch, [GO], auto_decompose_calls=calls)
    assert calls, "the same loop does decompose when nothing is stopping"


def test_a_restart_requested_mid_tick_spawns_the_first_card_and_leaves_the_rest(home, monkeypatch):
    """Dec 26: the request lands while the tick is running, so the claim of every later card is held."""
    ids = _cards(4)
    stopping = {"now": False}
    started: list[str] = []
    real = kbd.dispatch_once

    def fake_spawn(task, workspace, board=None):
        started.append(task.id)
        stopping["now"] = True  # the restart request arrives while the first worker is being started
        return os.getpid()

    monkeypatch.setattr(kbd, "dispatch_once", lambda conn, **kw_: real(conn, spawn_fn=fake_spawn, **kw_))
    dispatcher = _dispatcher(lambda: stopping["now"])
    result = dispatcher.tick_once_for_board(kb.DEFAULT_BOARD)
    assert len(started) == 1 and [s[0] for s in result.spawned] == started
    state = _state()
    rest = [tid for tid in ids if tid not in started]
    assert len(rest) == 3 and all(state[tid] == ("ready", 0, 1) for tid in rest), "only the 'created' event"


@pytest.mark.parametrize("lane", ["ready", "review", "send", "reply"])
def test_every_lane_stops_at_the_claim(home, lane):
    """One check in ``_dispatch_lane_task`` covers the ready, review, send and reply lanes."""
    (tid,) = _cards(1)
    before = _state()
    with kbc.connect_closing() as conn:
        row = conn.execute("SELECT id, assignee, status FROM tasks WHERE id = ?", (tid,)).fetchone()
        result = kbd.DispatchResult()
        taken = kbd._dispatch_lane_task(
            conn, row, "alpha", result, lane=lane, dry_run=False, ttl_seconds=None, board=None,
            failure_limit=3, spawn_fn=lambda *_a, **_k: pytest.fail("spawned"), per_profile_cap=None,
            per_profile_running={}, claims_stopped=lambda: True)
    assert taken is False and _state() == before
    assert not (result.skipped_nonspawnable or result.skipped_per_profile_capped or result.held_cap)


def test_no_board_is_ticked_once_stopping(home, monkeypatch):
    stopping = {"now": False}
    ticked: list[str] = []
    dispatcher = _dispatcher(lambda: stopping["now"])
    monkeypatch.setattr(dispatcher, "_board_slugs", lambda: ["one", "two", "three"])

    def tick(slug):
        ticked.append(slug)
        stopping["now"] = True
        return None

    monkeypatch.setattr(dispatcher, "tick_once_for_board", tick)
    assert dispatcher.tick_once() == [("one", None)] and ticked == ["one"]


def test_auto_decompose_stops_before_each_board_and_each_card(home, monkeypatch):
    from hermes_cli import kanban_decompose as decomp

    stopping = {"now": False}
    decomposed: list[str] = []

    def decompose(tid, author=None):
        decomposed.append(tid)
        stopping["now"] = True
        return SimpleNamespace(ok=False, reason="test")

    listed: list[str] = []
    monkeypatch.setattr(decomp, "list_triage_ids", lambda: listed.append(os.environ["HERMES_KANBAN_BOARD"]) or ["a", "b"])
    monkeypatch.setattr(decomp, "decompose_task", decompose)
    dispatcher = _dispatcher(lambda: stopping["now"])
    monkeypatch.setattr(dispatcher, "_board_slugs", lambda: ["one", "two"])
    dispatcher.auto_decompose_tick(10)
    assert decomposed == ["a"], "not the next card of this board"
    assert listed == ["one"], "not the next board either"

    # A request that lands on a board's LAST card still holds the next board.
    stopping["now"], decomposed[:], listed[:] = False, [], []
    monkeypatch.setattr(decomp, "list_triage_ids", lambda: listed.append(os.environ["HERMES_KANBAN_BOARD"]) or ["a"])
    dispatcher.auto_decompose_tick(10)
    assert decomposed == ["a"] and listed == ["one"]


def test_the_stop_is_logged_once_not_per_tick_or_card(home, caplog):
    dispatcher = _dispatcher(lambda: True)
    with caplog.at_level(logging.INFO, logger=kwd.logger.name):
        assert all(dispatcher.stopping() for _ in range(5))
    assert sum("claiming no more cards" in r.getMessage() for r in caplog.records) == 1


def test_without_a_runner_nothing_is_ever_held(home, spawned):
    """``hermes kanban dispatch`` and the daemon pass no callable and behave as before."""
    ids = _cards(2)
    dispatcher = _dispatcher()
    assert dispatcher.stopping() is False
    dispatcher.tick_once_for_board(kb.DEFAULT_BOARD)
    assert sorted(spawned) == sorted(ids)


@pytest.mark.parametrize("flags, expected", [
    ({}, False),
    ({"_restart_requested": True}, True),
    ({"_draining": True}, True),
    ({"_running": False}, True),
    ({"_external_drain_active": True}, False),
])
def test_what_counts_as_stopping(flags, expected):
    runner = _Runner([{}], {})
    runner.__dict__.update(flags)
    assert runner._kanban_stopping() is expected
