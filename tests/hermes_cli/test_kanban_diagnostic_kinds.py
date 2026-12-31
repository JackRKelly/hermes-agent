"""DIAGNOSTIC_EVENT_KINDS must be exactly the event kinds the diagnostics rules read.

Board-wide callers load only these kinds (heartbeats are never read), so a kind missing from the tuple makes
board diagnostics silently wrong. Two guards: every listed kind changes some rule's result when dropped, and
``compute_task_diagnostics`` hides unlisted kinds from every rule, so a rule reading one fails its own test.
"""
from __future__ import annotations

import os
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_diagnostics as kd
from hermes_cli.kanban_db_dispatch import UNVERIFIED_WORKER_FINGERPRINT

NOW = int(time.time())


def _ev(kind: str, age: int, payload: str | None = None, run_id=None) -> dict:
    return {"id": 0, "kind": kind, "payload": payload, "created_at": NOW - age, "run_id": run_id}


def _numbered(events: list[dict]) -> list[dict]:
    return [{**e, "id": i + 1} for i, e in enumerate(events)]


_BLOCKED = {"id": "t_x", "status": "blocked", "assignee": "b", "created_at": NOW - 10 * 86400}
# Fresh ``created_at`` so the stranded rule's fallback does not fire when the ready-making event is dropped.
_READY = {"id": "t_x", "status": "ready", "assignee": "b", "created_at": NOW - 60}
_RUNNING = {
    "id": "t_x", "status": "running", "assignee": "b", "created_at": NOW - 10 * 86400,
    "claim_expires": NOW - 86400, "claim_lock": f"{kb._host_prefix()}:1", "current_run_id": None,
    "last_heartbeat_at": None,
}
_PID = f'{{"pid": {os.getpid()}, "started_at": "{UNVERIFIED_WORKER_FINGERPRINT}"}}'
_PHANTOM = '{"phantom_cards": ["t_dead"]}'
_REFS = '{"phantom_refs": ["t_gone"]}'
_TERMINAL = '{"terminal_provider": true}'

# kind -> (task, events): the diagnostics differ between loading every event and loading all but ``kind``.
_SCENARIOS: dict[str, tuple[dict, list[dict]]] = {
    "blocked": (_BLOCKED, [_ev("blocked", 3 * 86400)]),
    "commented": (_BLOCKED, [_ev("blocked", 3 * 86400), _ev("commented", 86400)]),
    "unblocked": (_BLOCKED, [_ev("blocked", 3 * 86400), _ev("unblocked", 86400)]),
    "created": (_READY, [_ev("created", 7200)]),
    "promoted": (_READY, [_ev("promoted", 7200)]),
    "reclaimed": (_READY, [_ev("reclaimed", 7200)]),
    "completion_blocked_hallucination": (_BLOCKED, [_ev("completion_blocked_hallucination", 60, _PHANTOM)]),
    "suspected_hallucinated_references": (_BLOCKED, [_ev("suspected_hallucinated_references", 60, _REFS)]),
    "completed": (_BLOCKED, [_ev("completion_blocked_hallucination", 60, _PHANTOM), _ev("completed", 30)]),
    "edited": (_BLOCKED, [_ev("completion_blocked_hallucination", 60, _PHANTOM), _ev("edited", 30)]),
    "gave_up": (_BLOCKED, [_ev("gave_up", 60, _TERMINAL)]),
    "claimed": (_BLOCKED, [_ev("gave_up", 60, _TERMINAL), _ev("claimed", 30)]),
    "spawned": (_RUNNING, [_ev("spawned", 90000, _PID)]),
    "worker_bound": (_RUNNING, [_ev("worker_bound", 90000, _PID)]),
}


def _diagnostics(task: dict, events: list[dict]) -> list[dict]:
    got = kd.compute_task_diagnostics(task, _numbered(events), [], now=NOW)
    return [{k: d.to_dict().get(k) for k in ("kind", "severity", "title", "count", "data")} for d in got]


def test_scenarios_cover_every_listed_kind() -> None:
    assert set(_SCENARIOS) == set(kd.DIAGNOSTIC_EVENT_KINDS)


@pytest.mark.parametrize("kind", kd.DIAGNOSTIC_EVENT_KINDS)
def test_dropping_a_listed_kind_changes_the_diagnostics(kind: str) -> None:
    """Each listed kind is needed: a loader that left it out would show a different board."""
    task, events = _SCENARIOS[kind]
    full = _diagnostics(task, events)
    without = _diagnostics(task, [e for e in events if e["kind"] != kind])
    assert full != without, f"{kind} is listed but no rule result depends on it in this scenario"


def test_heartbeat_rows_never_change_the_diagnostics() -> None:
    for task, events in _SCENARIOS.values():
        noisy = events + [_ev("heartbeat", i) for i in range(20)]
        assert _diagnostics(task, events) == _diagnostics(task, noisy)


def test_rules_never_see_an_unlisted_kind(monkeypatch) -> None:
    """A rule that reads a kind missing from the tuple finds nothing in ANY caller, so its own test fails."""
    seen: set[str] = set()
    monkeypatch.setattr(kd, "_RULES", [lambda task, events, *_: seen.update(e["kind"] for e in events) or []])
    every = [e for _, events in _SCENARIOS.values() for e in events] + [_ev("heartbeat", 5), _ev("brand_new_kind", 5)]
    kd.compute_task_diagnostics(_BLOCKED, _numbered(every), [], now=NOW)
    assert seen == set(kd.DIAGNOSTIC_EVENT_KINDS)
