"""``kanban.fast_lane.approved_sends``: a send Jack approved gets its own slot past every cap.

Regression for Dec 26: an approved Slack send waited four minutes in ``ready`` because the
main-captain lane and all host slots were full. The lane only orders who runs first; the worker
still verifies the approval itself.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.kanban_db_dispatch_caps import FastLaneSettings, parse_fast_lane

GIB = 1024 * 1024  # KiB per GiB
SENDS = FastLaneSettings(created_by=(), max_running=2, approved_sends=1)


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
        spawns.append(task.id)
    return fake_spawn


def _park(conn, card: str, gate: str = "send-message") -> int:
    with kb.write_txn(conn):
        kb._append_event(conn, card, "blocked", {
            "reason": f"[awaiting-approval:{gate}] https://example.test channel=sms then=complete item=abc",
            "kind": "needs_input", "source_status": "ready", "actor": "main-captain"})
        return int(conn.execute("SELECT max(id) FROM task_events WHERE task_id = ?", (card,)).fetchone()[0])


def _approve(conn, card: str, park: int, *, source: str = "webapp:a1", author: str = "action-items") -> None:
    kb.add_comment(conn, card, author,
                   f'[jack-approved:default:{card}@{park}] "web: approve" source={source} binding=sha256:x')


def _send(conn, *, gate: str = "send-message", approve: bool = True, assignee: str = "captain",
          priority: int = 0) -> str:
    card = kb.create_task(conn, title="send", assignee=assignee, priority=priority, created_by="engineering")
    park = _park(conn, card, gate)
    if approve:
        _approve(conn, card, park)
    return card


def _builds(conn, n: int, assignee: str = "captain") -> list[str]:
    ids = []
    for i in range(n):
        tid = kb.create_task(conn, title=f"build {i}", assignee=assignee, priority=250, created_by="engineering")
        assert kb.claim_task(conn, tid) is not None
        ids.append(tid)
    return ids


def _status(conn, task_id: str) -> str:
    return kb.get_task(conn, task_id).status


def _tick(conn, spawn_fn, **kw):
    return kbd.dispatch_once(conn, spawn_fn=spawn_fn, fast_lane=kw.pop("fast_lane", SENDS), **kw)


def test_full_host_and_full_profile_still_admit_one_approved_send(kanban_home, spawns, spawn_fn):
    with kbc.connect() as conn:
        _builds(conn, 2)
        send = _send(conn)
        other = kb.create_task(conn, title="chore", assignee="captain", priority=900)
        res = _tick(conn, spawn_fn, max_in_progress=2, max_spawn=2, max_in_progress_per_profile=2)
        assert spawns == [send]
        assert res.fast_lane_spawned == [send]
        assert _status(conn, send) == "running"
        assert _status(conn, other) == "ready"


def test_second_approved_send_waits_when_the_caps_are_full(kanban_home, spawns, spawn_fn):
    with kbc.connect() as conn:
        _builds(conn, 2)
        first, second = _send(conn), _send(conn)
        _tick(conn, spawn_fn, max_in_progress=2)
        assert spawns == [first]
        assert _status(conn, second) == "ready"
        assert _tick(conn, spawn_fn, max_in_progress=3).fast_lane_spawned == []
        assert _status(conn, second) == "ready"


def test_second_approved_send_takes_a_normal_slot_ahead_of_other_ready_work(kanban_home, spawns, spawn_fn):
    with kbc.connect() as conn:
        busy = _builds(conn, 1, assignee="builder")
        first, second = _send(conn), _send(conn, priority=0)
        high = kb.create_task(conn, title="high", assignee="builder", priority=900)
        res = _tick(conn, spawn_fn, max_in_progress=len(busy) + 2)
        # One slot in the lane, one normal slot, and the send beats the higher-priority card to it.
        assert spawns == [first, second]
        assert res.fast_lane_spawned == [first]
        assert _status(conn, high) == "ready"


@pytest.mark.parametrize("case", ["no_approval", "forged_author", "telegram", "rejected", "done", "failed",
                                  "withdrawn", "merge_gate", "older_park", "other_item"])
def test_unqualified_cards_do_not_take_the_lane(kanban_home, spawns, spawn_fn, case):
    with kbc.connect() as conn:
        _builds(conn, 2)
        gate = "merge" if case == "merge_gate" else "send-email"
        card = _send(conn, gate=gate, approve=case not in {"no_approval", "forged_author", "telegram", "older_park",
                                                           "other_item"})
        first_park = int(conn.execute("SELECT max(id) FROM task_events WHERE task_id = ?", (card,)).fetchone()[0])
        if case == "older_park":
            # Jack approved the first park; a newer park was written after, so the approval is stale.
            _park(conn, card, "send-email")
        # Each case adds the one comment that disqualifies it (or the odd approval itself).
        extra = {
            "forged_author": lambda: _approve(conn, card, first_park, author="main-captain"),
            "telegram": lambda: _approve(conn, card, first_park, source="telegram:1"),
            "older_park": lambda: _approve(conn, card, first_park),
            "other_item": lambda: kb.add_comment(conn, card, "action-items",
                                                 '[jack-approved:default:t_other@1] "web: approve" source=webapp:a1'),
            "rejected": lambda: kb.add_comment(conn, card, "main-captain", "[jack-rejected:x] no"),
            "done": lambda: kb.add_comment(conn, card, "main-captain", "[action-done:send-email] 1 item=x"),
            "failed": lambda: kb.add_comment(conn, card, "main-captain", "[action-failed:send-email] x"),
            "withdrawn": lambda: kb.add_comment(conn, card, "main-captain", "[action-item-withdrawn:x] moot"),
        }
        if case in extra:
            extra[case]()
        res = _tick(conn, spawn_fn, max_in_progress=2)
        assert res.fast_lane_spawned == []
        assert spawns == []
        assert _status(conn, card) == "ready"


def test_critical_memory_pressure_spawns_nothing(kanban_home, spawns, spawn_fn, monkeypatch):
    monkeypatch.setattr(kbd, "_system_memory_sample",
                        lambda: {"mem_available_kib": 32 * 1024, "mem_total_kib": GIB})
    with kbc.connect() as conn:
        send = _send(conn)
        res = _tick(conn, spawn_fn)
        assert spawns == []
        assert res.fast_lane_spawned == []
        assert _status(conn, send) == "ready"


def test_elevated_memory_pressure_allows_one_spawn_in_total(kanban_home, spawns, spawn_fn, monkeypatch):
    monkeypatch.setattr(kbd, "_system_memory_sample",
                        lambda: {"mem_available_kib": 100 * 1024, "mem_total_kib": GIB})
    with kbc.connect() as conn:
        first, second = _send(conn), _send(conn)
        both = FastLaneSettings(created_by=(), max_running=2, approved_sends=2)
        res = _tick(conn, spawn_fn, fast_lane=both)
        assert spawns == [first]
        assert res.fast_lane_spawned == [first]
        assert _status(conn, second) == "ready"


def test_a_raw_pr_link_does_not_hold_an_approved_send(kanban_home, spawns, spawn_fn, monkeypatch):
    seen = []

    def guard(conn, task_id, *, lane):
        seen.append(lane)
        return "active_pr"

    monkeypatch.setattr(kbd, "check_respawn_guard", guard)
    with kbc.connect() as conn:
        send = _send(conn)
        _tick(conn, spawn_fn)
        assert spawns == [send]
        assert seen == ["ready"]


def test_any_other_respawn_guard_still_holds_an_approved_send(kanban_home, spawns, spawn_fn, monkeypatch):
    monkeypatch.setattr(kbd, "check_respawn_guard", lambda conn, task_id, *, lane: "recent_failure")
    with kbc.connect() as conn:
        send = _send(conn)
        res = _tick(conn, spawn_fn)
        assert spawns == []
        assert res.respawn_guarded == [(send, "recent_failure")]


def test_a_running_approved_send_holds_the_slot(kanban_home, spawns, spawn_fn):
    with kbc.connect() as conn:
        first, second = _send(conn), _send(conn)
        _tick(conn, spawn_fn, max_in_progress=1)
        # The host cap is full too, so the second send has neither the lane nor a normal slot.
        assert _tick(conn, spawn_fn, max_in_progress=1).fast_lane_spawned == []
        assert spawns == [first]
        # The worker records the send; the slot frees without waiting for the run to end.
        kb.add_comment(conn, first, "main-captain", "[action-done:send-message] 1 item=x")
        assert _tick(conn, spawn_fn, max_in_progress=1).fast_lane_spawned == [second]


def test_setting_absent_changes_nothing(kanban_home, spawns, spawn_fn):
    assert parse_fast_lane({"created_by": []}) is None
    assert parse_fast_lane({"approved_sends": {}}) == FastLaneSettings(created_by=(), max_running=2, approved_sends=1)
    assert parse_fast_lane({"approved_sends": {"max_running": 3}}).approved_sends == 3
    assert parse_fast_lane({"approved_sends": None}) is None
    # A present non-positive or invalid max_running is an explicit off, never one slot.
    for off in (0, -1, "off"):
        assert parse_fast_lane({"approved_sends": {"max_running": off}}) is None
    with kbc.connect() as conn:
        _builds(conn, 2)
        send = _send(conn)
        res = _tick(conn, spawn_fn, fast_lane=None, max_in_progress=2)
        assert spawns == []
        assert res.held_cap == 1
        assert _status(conn, send) == "ready"


def test_reply_lane_is_unchanged_and_still_refuses_an_approved_send(kanban_home, spawns, spawn_fn):
    lane = FastLaneSettings(created_by=("email-monitor",), max_running=2, reply_only=True, approved_sends=1)
    with kbc.connect() as conn:
        _builds(conn, 2)
        send = _send(conn)
        res = _tick(conn, spawn_fn, fast_lane=lane, max_in_progress=2)
        # The send used its own lane; the reply lane never took it.
        assert res.fast_lane_spawned == [send]
        assert parse_fast_lane({"created_by": ["email-monitor"], "reply_only": True}) == \
            FastLaneSettings(created_by=("email-monitor",), max_running=2, reply_only=True)


def test_a_scheduled_send_qualifies_once_it_wakes(kanban_home, spawns, spawn_fn):
    with kbc.connect() as conn:
        _builds(conn, 2)
        send = _send(conn)
        assert kb.schedule_task(conn, send, reason="send at 9am")
        assert _tick(conn, spawn_fn, max_in_progress=2).fast_lane_spawned == []
        assert kb.unblock_task(conn, send)
        assert _tick(conn, spawn_fn, max_in_progress=2).fast_lane_spawned == [send]
        assert spawns == [send]
