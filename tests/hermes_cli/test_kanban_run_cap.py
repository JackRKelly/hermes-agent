"""Run cap: the dispatcher parks a card that keeps burning real runs (2026-11-28 usage cut).

``check_respawn_guard`` returns ``"run_cap"`` when a card ran ``HERMES_KANBAN_MAX_RUNS_PER_DAY``
(12) real runs in 24 h or ``HERMES_KANBAN_MAX_RUNS_PER_CARD`` (40) since its newest
``run_cap_reset`` event; quota bounces, spawn refusals and reclaims never count, and 0 turns a cap
off. A dispatch pass on a capped ready card parks it ``needs_input`` with a ``[run-cap]`` reason
instead of skipping it silently every tick.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd

DAY = 86400
PER_DAY_ENV = "HERMES_KANBAN_MAX_RUNS_PER_DAY"
PER_CARD_ENV = "HERMES_KANBAN_MAX_RUNS_PER_CARD"


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    # The caps under test are the defaults unless a test sets them; the worker env must not leak in.
    for key in (PER_DAY_ENV, PER_CARD_ENV, "HERMES_KANBAN_TASK", DELEGATED_CHILD_ENV_MARKER):
        monkeypatch.delenv(key, raising=False)
    kb.init_db()
    return home


@pytest.fixture
def conn(kanban_home):
    with kbc.connect() as c:
        yield c


def _card(conn) -> str:
    return kb.create_task(conn, title="loops", assignee="builder")


def _runs(conn, tid: str, n: int, *, ago: int = 60, outcome: str | None = "crashed",
          summary: str | None = None) -> None:
    """``n`` runs started ``ago`` seconds back (``outcome None`` = still running)."""
    now = int(time.time())
    with kb.write_txn(conn):
        for i in range(n):
            started = now - ago - i
            conn.execute(
                "INSERT INTO task_runs (task_id, profile, status, outcome, summary, started_at, ended_at) "
                "VALUES (?, 'builder', ?, ?, ?, ?, ?)",
                (tid, outcome or "running", outcome, summary, started, None if outcome is None else started + 1),
            )


def _reset(conn, tid: str, ago: int = 0, *, as_text: bool = False) -> None:
    """A ``run_cap_reset`` event; ``as_text`` stores it the way ``strftime('%s','now')`` does."""
    at = int(time.time()) - ago
    with kb.write_txn(conn):
        conn.execute("INSERT INTO task_events (task_id, kind, created_at) VALUES (?, 'run_cap_reset', ?)",
                     (tid, str(at) if as_text else at))


def _guard(conn, tid: str):
    return kbd.check_respawn_guard(conn, tid, lane="ready")


# ---- per-day cap -------------------------------------------------------------------------------


def test_eleven_runs_in_a_day_do_not_guard(conn):
    tid = _card(conn)
    _runs(conn, tid, 11)
    assert _guard(conn, tid) is None


def test_twelve_runs_in_a_day_hit_the_cap(conn):
    tid = _card(conn)
    _runs(conn, tid, 12)
    assert _guard(conn, tid) == "run_cap"


def test_runs_older_than_a_day_do_not_count_toward_the_daily_cap(conn):
    tid = _card(conn)
    _runs(conn, tid, 11)
    _runs(conn, tid, 20, ago=DAY + 600)
    assert _guard(conn, tid) is None


# ---- per-card cap and its reset ----------------------------------------------------------------


def test_forty_runs_spread_beyond_a_day_hit_the_card_cap(conn):
    tid = _card(conn)
    _runs(conn, tid, 5)
    _runs(conn, tid, 35, ago=3 * DAY)
    assert _guard(conn, tid) == "run_cap"


def test_thirty_nine_runs_spread_beyond_a_day_do_not_guard(conn):
    tid = _card(conn)
    _runs(conn, tid, 4)
    _runs(conn, tid, 35, ago=3 * DAY)
    assert _guard(conn, tid) is None


def test_a_reset_newer_than_the_runs_lifts_the_card_cap(conn):
    tid = _card(conn)
    _runs(conn, tid, 40, ago=3 * DAY)
    _reset(conn, tid, ago=2 * DAY)
    assert _guard(conn, tid) is None


def test_a_reset_written_as_text_lifts_the_card_cap(conn):
    """The documented reset is ``strftime('%s','now')``, which SQLite stores as TEXT."""
    tid = _card(conn)
    _runs(conn, tid, 40, ago=3 * DAY)
    _reset(conn, tid, ago=2 * DAY, as_text=True)
    assert _guard(conn, tid) is None


def test_runs_after_the_reset_count_again(conn):
    tid = _card(conn)
    _runs(conn, tid, 40, ago=5 * DAY)
    _reset(conn, tid, ago=4 * DAY)
    _runs(conn, tid, 40, ago=2 * DAY)
    assert _guard(conn, tid) == "run_cap"


def test_the_newest_reset_wins(conn):
    tid = _card(conn)
    _reset(conn, tid, ago=6 * DAY)
    _runs(conn, tid, 40, ago=3 * DAY)
    _reset(conn, tid, ago=2 * DAY)
    assert _guard(conn, tid) is None
    # An older reset written after the newer one does not move the count back.
    _reset(conn, tid, ago=7 * DAY)
    assert _guard(conn, tid) is None


# ---- which runs count --------------------------------------------------------------------------


@pytest.mark.parametrize("outcome", ["rate_limited", "spawn_failed", "reclaimed"])
def test_uncounted_outcomes_never_trip_either_cap(conn, outcome):
    tid = _card(conn)
    _runs(conn, tid, 50, outcome=outcome)
    _runs(conn, tid, 50, ago=3 * DAY, outcome=outcome)
    assert not kbd._run_cap_hit(conn, tid, int(time.time()))
    # Behind a real (crashed) run as the latest, the guard reaches the cap check and still passes.
    _runs(conn, tid, 1, ago=1)
    assert _guard(conn, tid) is None


def test_a_running_run_counts(conn):
    tid = _card(conn)
    _runs(conn, tid, 11)
    _runs(conn, tid, 1, ago=1, outcome=None)
    assert _guard(conn, tid) == "run_cap"


# ---- env overrides -----------------------------------------------------------------------------


def test_per_day_env_changes_the_threshold(conn, monkeypatch):
    tid = _card(conn)
    _runs(conn, tid, 3)
    monkeypatch.setenv(PER_DAY_ENV, "3")
    assert _guard(conn, tid) == "run_cap"
    monkeypatch.setenv(PER_DAY_ENV, "4")
    assert _guard(conn, tid) is None


def test_per_card_env_changes_the_threshold(conn, monkeypatch):
    tid = _card(conn)
    _runs(conn, tid, 5, ago=3 * DAY)
    monkeypatch.setenv(PER_CARD_ENV, "5")
    assert _guard(conn, tid) == "run_cap"
    monkeypatch.setenv(PER_CARD_ENV, "6")
    assert _guard(conn, tid) is None


def test_zero_turns_the_daily_cap_off(conn, monkeypatch):
    tid = _card(conn)
    _runs(conn, tid, 30)
    monkeypatch.setenv(PER_DAY_ENV, "0")
    monkeypatch.setenv(PER_CARD_ENV, "100")
    assert _guard(conn, tid) is None


def test_zero_turns_the_card_cap_off(conn, monkeypatch):
    tid = _card(conn)
    _runs(conn, tid, 60, ago=3 * DAY)
    monkeypatch.setenv(PER_CARD_ENV, "0")
    assert _guard(conn, tid) is None
    # The daily cap still applies on its own.
    _runs(conn, tid, 12)
    assert _guard(conn, tid) == "run_cap"


def test_both_zero_never_caps(conn, monkeypatch):
    tid = _card(conn)
    _runs(conn, tid, 30)
    _runs(conn, tid, 60, ago=3 * DAY)
    monkeypatch.setenv(PER_DAY_ENV, "0")
    monkeypatch.setenv(PER_CARD_ENV, "0")
    assert _guard(conn, tid) is None


# ---- the dispatcher parks a capped card --------------------------------------------------------


@pytest.fixture
def spawns():
    return []


@pytest.fixture
def spawn_fn(spawns):
    def fake_spawn(task, workspace, board=None):
        spawns.append(task.id)
    return fake_spawn


def test_dispatch_parks_a_capped_card_needs_input(conn, all_assignees_spawnable, spawns, spawn_fn):
    tid = _card(conn)
    _runs(conn, tid, 12)
    res = kbd.dispatch_once(conn, spawn_fn=spawn_fn)
    assert (tid, "run_cap") in res.respawn_guarded
    assert spawns == []
    task = kb.get_task(conn, tid)
    assert (task.status, task.block_kind) == ("blocked", "needs_input")
    events = kb.list_events(conn, tid)
    assert {"reason": "run_cap"} in [e.payload for e in events if e.kind == "respawn_guarded"]
    reason = [e.payload for e in events if e.kind == "blocked"][-1]["reason"]
    assert reason.startswith("[run-cap]") and tid in reason


def test_dry_run_neither_blocks_nor_writes(conn, all_assignees_spawnable, spawns, spawn_fn):
    tid = _card(conn)
    _runs(conn, tid, 12)
    before = len(kb.list_events(conn, tid))
    res = kbd.dispatch_once(conn, spawn_fn=spawn_fn, dry_run=True)
    assert (tid, "run_cap") in res.respawn_guarded
    assert spawns == []
    assert kb.get_task(conn, tid).status == "ready"
    assert len(kb.list_events(conn, tid)) == before


def test_an_uncapped_card_still_spawns(conn, all_assignees_spawnable, spawns, spawn_fn):
    tid = _card(conn)
    _runs(conn, tid, 11)
    kbd.dispatch_once(conn, spawn_fn=spawn_fn)
    assert spawns == [tid]
