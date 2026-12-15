"""Dispatcher provider holds (Claude reserve for chat): a held provider starts no NEW card run.

Contract file: ``<root home>/state/provider-holds.json``. The effective provider is the card's
``provider_override`` first, else the assignee profile's ``model.provider``.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_provider_breaker as kbpb
from hermes_cli import kanban_provider_holds as kph

CLAUDE = "claude-sub"


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(kbd, "_system_memory_sample", dict)
    kbpb._provider_cache.clear()
    kph._last_logged.clear()
    for name, provider in (("p1", CLAUDE), ("p3", "openai")):
        prof = home / "profiles" / name
        prof.mkdir(parents=True)
        (prof / "config.yaml").write_text(f"model:\n  provider: {provider}\n")
    kb.init_db()
    with kbc.connect_closing() as conn:
        yield conn, home


def _hold(home, provider=CLAUDE, *, until=None, since=1797300000):
    (home / "state").mkdir(exist_ok=True)
    (home / "state" / "provider-holds.json").write_text(json.dumps({"holds": {provider: {
        "reason": "Claude reserve", "since": since, "until": until, "set_by": "test"}}}))


def _tick(conn, spawned):
    def spawn(task, workspace, board=None):
        spawned.append(task.id)
        return 90000 + len(spawned)
    return kbd.dispatch_once(conn, spawn_fn=spawn)


def _events(conn, tid):
    return [r["kind"] for r in conn.execute("SELECT kind FROM task_events WHERE task_id = ?", (tid,))]


def test_held_provider_skips_ready_card_and_leaves_it_untouched(board):
    conn, home = board
    tid = kb.create_task(conn, title="held", assignee="p1")
    _hold(home)
    spawned: list[str] = []
    res = _tick(conn, spawned)
    assert spawned == []
    assert (tid, "provider_reserved") in res.respawn_guarded
    row = conn.execute("SELECT status, consecutive_failures FROM tasks WHERE id = ?", (tid,)).fetchone()
    assert row["status"] == "ready" and not row["consecutive_failures"]
    _tick(conn, spawned)
    assert _events(conn, tid).count("provider_reserved") == 1  # once per hold, not per tick


def test_new_hold_since_records_a_new_event(board):
    conn, home = board
    tid = kb.create_task(conn, title="held", assignee="p1")
    _hold(home, since=1)
    _tick(conn, [])
    _hold(home, since=2)
    _tick(conn, [])
    assert _events(conn, tid).count("provider_reserved") == 2


def test_other_provider_profile_and_override_keep_spawning(board):
    conn, home = board
    other = kb.create_task(conn, title="codex profile", assignee="p3")
    leased = kb.create_task(conn, title="leased", assignee="p1")
    conn.execute("UPDATE tasks SET provider_override = 'openai-codex' WHERE id = ?", (leased,))
    conn.commit()
    _hold(home)
    spawned: list[str] = []
    _tick(conn, spawned)
    assert sorted(spawned) == sorted([other, leased])


def test_override_onto_held_provider_is_held_even_for_unheld_profile(board):
    conn, home = board
    tid = kb.create_task(conn, title="forced", assignee="p3")
    conn.execute("UPDATE tasks SET provider_override = ? WHERE id = ?", (CLAUDE, tid))
    conn.commit()
    _hold(home)
    spawned: list[str] = []
    _tick(conn, spawned)
    assert spawned == []


def test_review_lane_honors_hold(board, monkeypatch):
    conn, home = board
    tid = kb.create_task(conn, title="review me", assignee="p1")
    conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (tid,))
    conn.commit()
    monkeypatch.setattr(kbd, "review_dispatch_enabled", lambda: True)
    rows = [conn.execute("SELECT id, assignee, status FROM tasks WHERE id = ?", (tid,)).fetchone()]
    assert kbd._any_spawnable_review(conn, rows) is True
    _hold(home)
    assert kbd._any_spawnable_review(conn, rows) is False
    spawned: list[str] = []
    res = _tick(conn, spawned)
    assert spawned == [] and (tid, "provider_reserved") in res.respawn_guarded


def test_expired_until_is_no_hold_and_future_until_is(board):
    conn, home = board
    _hold(home, until=int(time.time()) - 5)
    assert kph.active_holds() == {}
    _hold(home, until=int(time.time()) + 600)
    assert CLAUDE in kph.active_holds()


@pytest.mark.parametrize("content", ["{not json", '{"holds": []}', '{"nope": 1}', "[]"])
def test_malformed_file_is_no_hold_and_never_raises(board, content, caplog):
    conn, home = board
    (home / "state").mkdir()
    (home / "state" / "provider-holds.json").write_text(content)
    tid = kb.create_task(conn, title="runs", assignee="p1")
    spawned: list[str] = []
    _tick(conn, spawned)
    _tick(conn, spawned)
    assert spawned == [tid]
    assert sum("provider holds ignored" in r.message for r in caplog.records) <= 1


def test_missing_file_is_no_hold(board):
    conn, _ = board
    tid = kb.create_task(conn, title="runs", assignee="p1")
    spawned: list[str] = []
    _tick(conn, spawned)
    assert spawned == [tid]


def test_dry_run_reports_without_writing_event(board):
    conn, home = board
    tid = kb.create_task(conn, title="held", assignee="p1")
    _hold(home)
    res = kbd.dispatch_once(conn, dry_run=True)
    assert (tid, "provider_reserved") in res.respawn_guarded
    assert "provider_reserved" not in _events(conn, tid)
