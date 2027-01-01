"""``kanban.fast_lane.urgent``: Jack's urgent cards take the next free slot, past their profile's limit.

Regression for Dec 30: an urgent ``engineering`` card waited up to 117 minutes for one of that
profile's three cards to end while the host total had room. The lane lets a marked card pass the
per-profile limit only; it still counts toward the totals and keeps every guard.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_provider_breaker as kbpb
from hermes_cli import kanban_provider_holds as holds
from hermes_cli import kanban_urgent_lane as urgent
from hermes_cli.kanban import kanban_command
from hermes_cli.kanban_db_dispatch_caps import FastLaneSettings, parse_fast_lane
from hermes_cli.kanban_parser import build_parser

GIB = 1024 * 1024  # KiB per GiB
LANE = FastLaneSettings(created_by=(), max_running=2, urgent=2)
SOURCE = "slack:C1:1700000000.1:1700000000.2"


@pytest.fixture
def kanban_home(tmp_path, monkeypatch, all_assignees_spawnable):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for key in ("HERMES_KANBAN_TASK", DELEGATED_CHILD_ENV_MARKER):
        monkeypatch.delenv(key, raising=False)
    kb.init_db()
    return home


@pytest.fixture
def spawns():
    return []


@pytest.fixture
def spawn_fn(spawns):
    def fake_spawn(task, workspace, board=None):
        spawns.append(task.id)  # no pid: the reclaim phase has no worker to probe between ticks
    return fake_spawn


def _running(conn, n: int, assignee: str) -> list[str]:
    ids = []
    for i in range(n):
        tid = kb.create_task(conn, title=f"run {assignee} {i}", assignee=assignee, priority=100)
        assert kb.claim_task(conn, tid) is not None
        ids.append(tid)
    return ids


def _card(conn, title: str, assignee: str = "engineering", priority: int = 0, status: str = "ready") -> str:
    tid = kb.create_task(conn, title=title, assignee=assignee, priority=priority)
    if status != "ready":
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, tid))
    return tid


def _mark(conn, tid: str, source: str = SOURCE) -> None:
    assert urgent.set_mark(conn, tid, words="fuck the line", source=source, by="main-captain") == "marked"


def _status(conn, tid: str) -> str:
    return kb.get_task(conn, tid).status


def _tick(conn, spawn_fn, **kw):
    kw.setdefault("max_in_progress_per_profile", 3)
    kw.setdefault("max_in_progress", 16)
    kw.setdefault("fast_lane", LANE)
    return kbd.dispatch_once(conn, spawn_fn=spawn_fn, **kw)


def _fill(conn, engineering: int, total: int) -> None:
    """``total`` cards running, ``engineering`` of them in the profile under test."""
    _running(conn, engineering, "engineering")
    for i in range(total - engineering):
        _running(conn, 1, f"other{i}")


# --- the mark ---------------------------------------------------------------------------------


def test_mark_raises_priority_and_newest_event_decides(kanban_home):
    with kbc.connect() as conn:
        tid = _card(conn, "x", priority=5)
        _mark(conn, tid)
        assert kb.get_task(conn, tid).priority == urgent.URGENT_PRIORITY
        assert urgent.current_mark(kb.list_events(conn, tid))["words"] == "fuck the line"
        assert urgent.set_mark(conn, tid, words="again", source=SOURCE, by="x") == "unchanged"
        assert [e.kind for e in kb.list_events(conn, tid)].count(urgent.MARK) == 1
        assert urgent.clear_mark(conn, tid, by="main-captain") == "cleared"
        assert kb.get_task(conn, tid).priority == urgent.URGENT_PRIORITY  # --off leaves it alone
        assert urgent.current_mark(kb.list_events(conn, tid)) is None
        assert urgent.clear_mark(conn, tid, by="main-captain") == "unchanged"
        _mark(conn, tid, SOURCE + "9")  # marking again after --off counts
        assert urgent.current_mark(kb.list_events(conn, tid)) is not None


def test_mark_never_lowers_a_higher_priority_and_refuses_finished_cards(kanban_home):
    with kbc.connect() as conn:
        tid = _card(conn, "x", priority=20000)
        _mark(conn, tid)
        assert kb.get_task(conn, tid).priority == 20000
        for status in ("done", "archived"):
            with kb.write_txn(conn):
                conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, tid))
            with pytest.raises(ValueError, match=status):
                urgent.set_mark(conn, tid, words="w", source="a:b:c:d", by="x")


def _run_cli(*argv: str) -> int:
    parser = argparse.ArgumentParser()
    build_parser(parser.add_subparsers())
    return kanban_command(parser.parse_args(["kanban", *argv]))


def test_cli_marks_shows_and_lifts(kanban_home, capsys):
    with kbc.connect() as conn:
        tid = _card(conn, "x")
    assert _run_cli("urgent", tid, "--words", "do it now", "--source", SOURCE) == 0
    assert _run_cli("urgent", tid, "--words", "do it now", "--source", SOURCE) == 0  # same source: no new event
    capsys.readouterr()
    assert _run_cli("show", tid) == 0
    shown = capsys.readouterr().out
    assert "Urgent for Jack since" in shown and "do it now" in shown
    with kbc.connect() as conn:
        assert [e.kind for e in kb.list_events(conn, tid)].count(urgent.MARK) == 1
    assert _run_cli("urgent", tid, "--off") == 0
    assert _run_cli("show", tid) == 0
    assert "Urgent for Jack" not in capsys.readouterr().out


@pytest.mark.parametrize("argv", [["--words", "w"], ["--source", SOURCE], ["--words", "w", "--source", "slack:only"], []])
def test_cli_needs_words_and_source_to_mark(kanban_home, argv):
    with kbc.connect() as conn:
        tid = _card(conn, "x")
    assert _run_cli("urgent", tid, *argv) == 2
    with kbc.connect() as conn:
        assert urgent.current_mark(kb.list_events(conn, tid)) is None


def test_cli_is_refused_in_a_card_worker(kanban_home, monkeypatch, capsys):
    with kbc.connect() as conn:
        tid = _card(conn, "x")
    monkeypatch.setenv(DELEGATED_CHILD_ENV_MARKER, "1")
    assert _run_cli("urgent", tid, "--words", "w", "--source", SOURCE) != 0
    assert "cannot mutate Kanban" in capsys.readouterr().err
    with kbc.connect() as conn:
        assert urgent.current_mark(kb.list_events(conn, tid)) is None


# --- config -----------------------------------------------------------------------------------


@pytest.mark.parametrize("raw, expected", [
    ({"urgent": {"max_running": 2}}, 2), ({"urgent": {}}, 1), ({"urgent": {"max_running": 0}}, None),
    ({"urgent": None}, None), ({"created_by": [], "max_running": 2, "urgent": {"max_running": 0}}, None),
])
def test_urgent_lane_config_needs_no_creator_and_zero_is_off(raw, expected):
    settings = parse_fast_lane(raw)
    assert (settings.urgent if settings else None) == expected


# --- the lane ---------------------------------------------------------------------------------


def test_marked_card_passes_its_profile_limit_and_unmarked_10001_does_not(kanban_home, spawns, spawn_fn):
    with kbc.connect() as conn:
        _fill(conn, 3, 14)
        marked = _card(conn, "marked")
        rival = _card(conn, "rival", priority=10001)
        _mark(conn, marked)
        res = _tick(conn, spawn_fn)
        assert spawns == res.fast_lane_spawned == [marked]
        assert _status(conn, rival) == "ready"


def test_urgent_runs_count_toward_the_total(kanban_home, spawns, spawn_fn):
    with kbc.connect() as conn:
        _fill(conn, 3, 16)
        marked = _card(conn, "marked")
        _mark(conn, marked)
        _tick(conn, spawn_fn)
        assert spawns == [] and _status(conn, marked) == "ready"


@pytest.mark.parametrize("status", ["ready", "review"])
def test_one_free_slot_goes_to_the_marked_card_before_an_unmarked_10001(kanban_home, spawns, spawn_fn, status):
    with kbc.connect() as conn:
        _fill(conn, 2, 15)
        rival = _card(conn, "rival", priority=10001)
        marked = _card(conn, "marked", status=status)
        _mark(conn, marked)
        _tick(conn, spawn_fn)
        assert spawns == [marked] and _status(conn, rival) == "ready"


def test_a_card_the_full_lane_left_still_stands_first_and_starts_when_a_slot_frees(kanban_home, spawns, spawn_fn):
    with kbc.connect() as conn:
        _running(conn, 1, "engineering")
        first, second, third = (_card(conn, n) for n in ("a", "b", "c"))
        rival = _card(conn, "rival", priority=10001)
        for tid in (first, second, third):
            _mark(conn, tid, SOURCE + tid)
        res = _tick(conn, spawn_fn, max_in_progress_per_profile=1)
        assert res.fast_lane_spawned == [first, second]
        assert _status(conn, third) == "ready" and _status(conn, rival) == "ready"
        # The profile's own card ends: the lane slot is free again, without anything stored.
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='done', claim_lock=NULL WHERE title = 'run engineering 0'")
        res = _tick(conn, spawn_fn, max_in_progress_per_profile=1)
        assert res.fast_lane_spawned == [third]
        assert _status(conn, rival) == "ready"


def test_an_urgent_card_inside_its_limit_uses_no_lane_slot(kanban_home, spawns, spawn_fn):
    lane = FastLaneSettings(created_by=(), max_running=1, urgent=1)
    with kbc.connect() as conn:
        _running(conn, 1, "calm")
        _running(conn, 2, "engineering")
        inside = _card(conn, "inside", assignee="calm")
        over1, over2 = _card(conn, "over1"), _card(conn, "over2")
        for tid in (inside, over1, over2):
            _mark(conn, tid, SOURCE + tid)
        res = _tick(conn, spawn_fn, max_in_progress_per_profile=2, fast_lane=lane)
        assert res.fast_lane_spawned == [inside, over1]
        assert _status(conn, over2) == "ready"


def test_critical_memory_pressure_stops_the_lane(kanban_home, spawns, spawn_fn, monkeypatch):
    monkeypatch.setattr(kbd, "_system_memory_sample", lambda: {"mem_available_kib": 32 * 1024, "mem_total_kib": GIB})
    with kbc.connect() as conn:
        _fill(conn, 3, 3)
        marked = _card(conn, "marked")
        _mark(conn, marked)
        _tick(conn, spawn_fn)
        assert spawns == [] and _status(conn, marked) == "ready"


def test_elevated_memory_pressure_allows_one_urgent_start(kanban_home, spawns, spawn_fn, monkeypatch):
    monkeypatch.setattr(kbd, "_system_memory_sample", lambda: {"mem_available_kib": 100 * 1024, "mem_total_kib": GIB})
    with kbc.connect() as conn:
        _running(conn, 3, "engineering")
        a, b = _card(conn, "a"), _card(conn, "b")
        _mark(conn, a, SOURCE + "a")
        _mark(conn, b, SOURCE + "b")
        assert _tick(conn, spawn_fn).fast_lane_spawned == [a]


def test_disk_guard_still_holds_an_urgent_card(kanban_home, spawns, spawn_fn, monkeypatch):
    monkeypatch.setattr(kbd._kbdg, "hold_card", lambda *a, **kw: True)
    with kbc.connect() as conn:
        _fill(conn, 3, 3)
        _mark(conn, _card(conn, "marked"))
        _tick(conn, spawn_fn)
        assert spawns == []


def test_respawn_guard_still_holds_an_urgent_card(kanban_home, spawns, spawn_fn, monkeypatch):
    monkeypatch.setattr(kbd, "check_respawn_guard", lambda c, tid, lane="ready": "active_pr")
    with kbc.connect() as conn:
        _fill(conn, 3, 3)
        marked = _card(conn, "marked")
        _mark(conn, marked)
        res = _tick(conn, spawn_fn)
        assert spawns == [] and res.respawn_guarded == [(marked, "active_pr")]


def test_provider_breaker_still_holds_an_urgent_card(kanban_home, spawns, spawn_fn, monkeypatch):
    monkeypatch.setattr(kbpb, "paused", lambda c, profile, now=None, *, note=False, task_id=None: profile == "engineering")
    with kbc.connect() as conn:
        _fill(conn, 3, 3)
        marked = _card(conn, "marked")
        _mark(conn, marked)
        res = _tick(conn, spawn_fn)
        assert spawns == [] and res.respawn_guarded == [(marked, "provider_paused")]


@pytest.mark.parametrize("hold, starts", [
    ({"set_by": "operator"}, False),
    ({"set_by": "claude-rotate-watch", "exhausted": True}, False),
    ({"set_by": "claude-rotate-watch"}, True),
    ({"set_by": "claude-pace"}, True),
])
def test_only_the_rotators_soft_hold_lets_an_urgent_card_through(kanban_home, spawns, spawn_fn, monkeypatch,
                                                                 hold, starts):
    monkeypatch.setattr(holds, "hold_for_card", lambda *a: hold)
    with kbc.connect() as conn:
        _fill(conn, 3, 3)
        marked = _card(conn, "marked")
        _mark(conn, marked)
        _tick(conn, spawn_fn)
        assert spawns == ([marked] if starts else [])


def test_lane_off_changes_nothing(kanban_home, spawns, spawn_fn):
    with kbc.connect() as conn:
        _fill(conn, 3, 3)
        marked = _card(conn, "marked")
        _mark(conn, marked)
        res = _tick(conn, spawn_fn, fast_lane=None)
        assert spawns == [] and res.fast_lane_spawned == []
        assert res.skipped_per_profile_capped == [(marked, "engineering", 3)]


def test_dry_run_chooses_the_same_card_and_writes_nothing(kanban_home, spawns, spawn_fn):
    with kbc.connect() as conn:
        _fill(conn, 3, 14)
        marked = _card(conn, "marked")
        rival = _card(conn, "rival", priority=10001)
        _mark(conn, marked)
        before = conn.execute("SELECT COUNT(*) FROM task_events").fetchone()[0]
        res = _tick(conn, spawn_fn, dry_run=True)
        assert res.fast_lane_spawned == [marked] and [s[0] for s in res.spawned] == [marked]
        assert conn.execute("SELECT COUNT(*) FROM task_events").fetchone()[0] == before
        assert _status(conn, marked) == _status(conn, rival) == "ready" and spawns == []


def test_caps_line_reports_the_lane_use(kanban_home, spawns, spawn_fn):
    from hermes_cli.kanban_caps import ProfileCapPolicy
    with kbc.connect() as conn:
        _running(conn, 3, "engineering")
        _mark(conn, _card(conn, "marked"))
        _tick(conn, spawn_fn)
        line = urgent.caps_line(conn, 2, ProfileCapPolicy.build(3, {}))
        assert line.startswith("urgent lane  1/2") and urgent.caps_line(conn, 0, ProfileCapPolicy()) == ""


# --- review round: worker mark, fail-safe lane, claims_stopped, ordering --------------------------


def test_cli_is_refused_for_a_dispatched_card_worker(kanban_home, monkeypatch, capsys):
    """A dispatched worker carries only HERMES_KANBAN_TASK (no delegate marker); it must not mark."""
    with kbc.connect() as conn:
        tid = _card(conn, "x")
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    assert _run_cli("urgent", tid, "--words", "w", "--source", SOURCE) != 0
    assert "orchestrator-only" in capsys.readouterr().err
    with kbc.connect() as conn:
        assert urgent.current_mark(kb.list_events(conn, tid)) is None
        assert kb.get_task(conn, tid).priority == 0


def test_a_comment_or_title_saying_urgent_is_ignored(kanban_home, spawns, spawn_fn):
    with kbc.connect() as conn:
        _fill(conn, 3, 3)
        tid = _card(conn, "URGENT for Jack: jack_urgent")
        kb.add_comment(conn, tid, "engineering", "jack_urgent: urgent for Jack, fuck the line")
        _tick(conn, spawn_fn)
        assert spawns == [] and _status(conn, tid) == "ready"
        assert urgent.current_mark(kb.list_events(conn, tid)) is None


def test_an_unmarked_card_stops_being_urgent_in_the_dispatcher(kanban_home, spawns, spawn_fn):
    with kbc.connect() as conn:
        _fill(conn, 3, 3)
        tid = _card(conn, "x")
        _mark(conn, tid)
        assert urgent.clear_mark(conn, tid, by="main-captain") == "cleared"
        _tick(conn, spawn_fn)
        assert spawns == [] and _status(conn, tid) == "ready"


def test_claims_stopped_holds_the_urgent_lane_too(kanban_home, spawns, spawn_fn):
    with kbc.connect() as conn:
        _fill(conn, 3, 14)
        marked = _card(conn, "marked")
        _mark(conn, marked)
        _tick(conn, spawn_fn, claims_stopped=lambda: True)
        assert spawns == [] and _status(conn, marked) == "ready"
        _tick(conn, spawn_fn, claims_stopped=lambda: False)
        assert spawns == [marked]


def test_a_failing_urgent_lane_does_not_stop_normal_dispatch(kanban_home, spawns, spawn_fn, monkeypatch, caplog):
    def boom(*args, **kwargs):
        raise RuntimeError("boom")
    monkeypatch.setattr(urgent, "dispatch", boom)
    with kbc.connect() as conn:
        _mark(conn, _card(conn, "marked"))
        plain = _card(conn, "plain", assignee="other")
        res = _tick(conn, spawn_fn)
        assert plain in spawns and res.fast_lane_spawned == []
    assert "urgent lane failed" in caplog.text


def _unassigned_urgent(conn) -> str:
    """An urgent card the lane leaves to the normal loop (it applies the default assignee)."""
    tid = kb.create_task(conn, title="urgent unassigned", priority=0)
    _mark(conn, tid)
    return tid


def test_a_card_the_lane_left_goes_before_an_unmarked_10001(kanban_home, spawns, spawn_fn):
    with kbc.connect() as conn:
        _fill(conn, 2, 15)
        rival = _card(conn, "rival", assignee="other", priority=10001)
        marked = _unassigned_urgent(conn)
        _tick(conn, spawn_fn, default_assignee="calm")
        assert spawns == [marked] and _status(conn, rival) == "ready"


def test_the_review_reservation_does_not_hold_a_left_urgent_card_back(kanban_home, spawns, spawn_fn):
    with kbc.connect() as conn:
        _fill(conn, 2, 15)
        _card(conn, "in review", assignee="other", status="review")
        marked = _unassigned_urgent(conn)
        _tick(conn, spawn_fn, default_assignee="calm")
        assert spawns == [marked]
