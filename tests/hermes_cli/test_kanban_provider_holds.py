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
from hermes_cli.kanban_db_dispatch_caps import FastLaneSettings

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
    _write_holds(home, {provider: {"reason": "Claude reserve", "since": since, "until": until, "set_by": "test"}})


def _write_holds(home, holds):
    (home / "state").mkdir(exist_ok=True)
    (home / "state" / "provider-holds.json").write_text(json.dumps({"holds": holds}))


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
    conn.execute("UPDATE tasks SET model_override = 'm', provider_override = 'openai-codex' WHERE id = ?", (leased,))
    conn.commit()
    _hold(home)
    spawned: list[str] = []
    _tick(conn, spawned)
    assert sorted(spawned) == sorted([other, leased])


def test_override_onto_held_provider_is_held_even_for_unheld_profile(board):
    conn, home = board
    tid = kb.create_task(conn, title="forced", assignee="p3")
    conn.execute("UPDATE tasks SET model_override = 'm', provider_override = ? WHERE id = ?", (CLAUDE, tid))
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
    assert sum("provider holds (" in r.message for r in caplog.records) <= 1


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


def _bad_record(**fields):
    return {"reason": "r", "since": 1797300000, "until": None, "set_by": "t", **fields}


@pytest.mark.parametrize("record", [
    _bad_record(since=[1]), _bad_record(since={"a": 1}), _bad_record(since=2**70), _bad_record(since="x"),
    _bad_record(since=-1), _bad_record(since=True), _bad_record(until="soon"), _bad_record(until=[1]),
    "not an object", None, [], 5,
], ids=["since-list", "since-dict", "since-huge", "since-string", "since-negative", "since-bool",
        "until-string", "until-list", "record-string", "record-null", "record-list", "record-int"])
def test_malformed_hold_record_is_ignored_and_dispatch_continues(board, record):
    """Every hold field is untrusted: one bad record drops that hold only and never stops a tick."""
    conn, home = board
    held = kb.create_task(conn, title="claude", assignee="p1")
    other = kb.create_task(conn, title="codex", assignee="p3")
    _write_holds(home, {CLAUDE: record})
    spawned: list[str] = []
    res = _tick(conn, spawned)
    assert sorted(spawned) == sorted([held, other])
    assert (held, "provider_reserved") not in res.respawn_guarded


def test_null_since_is_a_valid_hold(board):
    conn, home = board
    tid = kb.create_task(conn, title="held", assignee="p1")
    _hold(home, since=None)
    spawned: list[str] = []
    _tick(conn, spawned)
    _tick(conn, spawned)
    assert spawned == [] and _events(conn, tid).count("provider_reserved") == 1


def test_one_bad_record_does_not_cancel_a_good_hold_on_another_provider(board):
    conn, home = board
    claude = kb.create_task(conn, title="claude", assignee="p1")
    codex = kb.create_task(conn, title="codex", assignee="p3")
    _write_holds(home, {CLAUDE: _bad_record(), "openai": _bad_record(since=[1])})
    spawned: list[str] = []
    _tick(conn, spawned)
    assert spawned == [codex] and claude not in spawned


def test_fast_lane_card_honors_hold_and_bad_hold_fails_open(board):
    conn, home = board
    settings = FastLaneSettings(created_by=("fast-user",), max_running=2)
    tid = kb.create_task(conn, title="fast", assignee="p1", created_by="fast-user")
    _hold(home)
    spawned: list[str] = []
    res = kbd.dispatch_once(conn, spawn_fn=lambda t, w, board=None: spawned.append(t.id) or 1, fast_lane=settings)
    assert spawned == [] and (tid, "provider_reserved") in res.respawn_guarded
    _write_holds(home, {CLAUDE: _bad_record(since=[1])})
    kbd.dispatch_once(conn, spawn_fn=lambda t, w, board=None: spawned.append(t.id) or 1, fast_lane=settings)
    assert spawned == [tid]


def test_disallowed_override_is_judged_on_the_provider_that_actually_runs(board, monkeypatch):
    """The override policy would clear this override before the spawn, so the card runs on p1's Claude and is held
    by a Claude hold, and a hold on the override's provider does not apply."""
    from hermes_cli import kanban_override_policy as kbop
    conn, home = board
    tid = kb.create_task(conn, title="leased", assignee="p1")
    # Created before the policy is patched (create_task consults it); it stays ready until the second half.
    fresh = kb.create_task(conn, title="fresh", assignee="p1", triage=True)
    for card in (tid, fresh):
        conn.execute("UPDATE tasks SET model_override = 'm', provider_override = 'openai-codex' WHERE id = ?", (card,))
    conn.commit()
    monkeypatch.setattr(kbop, "check_override", lambda *a, **k: "refused")
    _hold(home, "openai-codex")
    spawned: list[str] = []
    _tick(conn, spawned)
    assert spawned == [tid]  # Claude is not held; the refused codex override is not what runs
    # A fresh ready card (the first one is running now): the reserve-leak direction. Claude is held and the
    # refused codex override must not let this card slip past it.
    conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (fresh,))
    conn.commit()
    _hold(home)
    spawned.clear()
    res = _tick(conn, spawned)
    assert spawned == []  # held on the profile's own provider
    assert (fresh, "provider_reserved") in res.respawn_guarded


def _exempt_hold(home, exempt):
    _write_holds(home, {CLAUDE: _bad_record(exempt=exempt)})


def test_exempt_card_spawns_while_other_card_on_held_provider_stays_ready(board):
    conn, home = board
    urgent = kb.create_task(conn, title="urgent", assignee="p1")
    other = kb.create_task(conn, title="routine", assignee="p1")
    _exempt_hold(home, [urgent])
    spawned: list[str] = []
    res = _tick(conn, spawned)
    assert spawned == [urgent]
    assert (other, "provider_reserved") in res.respawn_guarded
    assert (urgent, "provider_reserved") not in res.respawn_guarded
    assert conn.execute("SELECT status FROM tasks WHERE id = ?", (other,)).fetchone()["status"] == "ready"
    assert "provider_reserved" not in _events(conn, urgent)


@pytest.mark.parametrize("exempt", ["ALL", {"t": 1}, 5, True, [1, None, ["x"]]],
                         ids=["string", "dict", "int", "bool", "no-strings"])
def test_malformed_exempt_keeps_the_hold_for_everyone(board, exempt, caplog):
    conn, home = board
    tid = kb.create_task(conn, title="claude", assignee="p1")
    _exempt_hold(home, exempt)
    with caplog.at_level("WARNING", logger=kph.log.name):
        spawned: list[str] = []
        res = _tick(conn, spawned)
        _tick(conn, spawned)
    assert spawned == [] and (tid, "provider_reserved") in res.respawn_guarded
    assert len([r for r in caplog.records if "exempt" in r.getMessage()]) == 1  # warned once, not per tick


def test_exempt_list_drops_non_strings_and_still_exempts_the_valid_ids(board):
    conn, home = board
    urgent = kb.create_task(conn, title="urgent", assignee="p1")
    other = kb.create_task(conn, title="routine", assignee="p1")
    _exempt_hold(home, [None, 7, urgent])
    spawned: list[str] = []
    _tick(conn, spawned)
    assert spawned == [urgent] and other not in spawned


def test_exemption_is_per_provider_and_empty_or_missing_exempt_keeps_the_hold(board):
    conn, home = board
    tid = kb.create_task(conn, title="claude", assignee="p1")
    _write_holds(home, {CLAUDE: _bad_record(), "openai": _bad_record(exempt=[tid])})
    assert kph.hold_for_card(conn, tid, "p1") is not None  # another provider's exempt list never applies
    _write_holds(home, {CLAUDE: _bad_record(exempt=[])})
    assert kph.hold_for_card(conn, tid, "p1") is not None
    _write_holds(home, {CLAUDE: _bad_record()})  # no exempt key at all
    assert kph.hold_for_card(conn, tid, "p1") is not None


def test_review_lane_reservation_honors_exemption(board, monkeypatch):
    conn, home = board
    urgent = kb.create_task(conn, title="urgent review", assignee="p1")
    other = kb.create_task(conn, title="routine review", assignee="p1")
    conn.execute("UPDATE tasks SET status = 'review' WHERE id IN (?, ?)", (urgent, other))
    conn.commit()
    monkeypatch.setattr(kbd, "review_dispatch_enabled", lambda: True)
    _exempt_hold(home, [urgent])
    assert kph.is_reserved(conn, urgent, "p1") is False
    assert kph.is_reserved(conn, other, "p1") is True
