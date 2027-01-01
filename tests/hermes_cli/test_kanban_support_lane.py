"""Support urgency is structural, bounded and independent of manual urgency."""
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_urgent_lane as urgent
from hermes_cli.kanban_db_dispatch_caps import parse_fast_lane
from tests.hermes_cli.test_kanban_urgent_lane import _card, _mark, _running, _tick

pytest_plugins = ["tests.hermes_cli.test_kanban_urgent_lane"]

SUPPORT = {"max_running": 2, "words": "support first", "source": "telegram:a:b:c"}
LINE = "[customer-origin] slack:C1:123.4 contact=Jane Doe"
CAPTAIN = "support-captain"


@pytest.fixture
def db(kanban_home):
    with kbc.connect_closing() as conn:
        yield conn


def tick(db, spawn_fn, **kwargs):
    kwargs.setdefault("fast_lane", parse_fast_lane({"support": SUPPORT}))
    return _tick(db, spawn_fn, **kwargs)


def fix(db, parent, **kwargs):
    return kb.create_task(db, title="fix", assignee="engineering",
                          body=f"{LINE} (inherited from {parent})", **kwargs)


@pytest.mark.parametrize("total", ["max_in_progress", "max_spawn"])
def test_full_total_only_answers_pass(db, spawn_fn, spawns, total):
    _running(db, 3, CAPTAIN)
    _running(db, 13, "engineering")
    answer = _card(db, "answer", CAPTAIN)
    fix(db, answer)
    _card(db, "ordinary", "other")
    limits = {"max_in_progress": None, total: 16}
    tick(db, spawn_fn, **limits)
    assert spawns == [answer]
    tick(db, spawn_fn, **limits)
    assert spawns == [answer]


def test_held_reply_never_falls_through(db, spawn_fn, spawns):
    key = "email:thread:message"
    draft = kb.create_task(db, title="draft", assignee=CAPTAIN, created_by="email-monitor",
                           idempotency_key=key, body=f"[reply-draft] {key}\ntext", model_override="sonnet")
    _mark(db, draft)
    lane = parse_fast_lane({"support": SUPPORT, "urgent": {}, "created_by": ["email-monitor"],
                            "reply_only": True, "max_running": 1})
    from hermes_cli import kanban_reply_lane as replies
    from unittest.mock import patch
    with patch.object(replies, "capacity", side_effect=[False, True, True]):
        tick(db, spawn_fn, fast_lane=lane)
    assert not spawns


def marks(db, tid):
    return [e.payload or {} for e in kb.list_events(db, tid) if e.kind == urgent.MARK]


def priority(db, tid):
    task = kb.get_task(db, tid)
    assert task is not None
    return task.priority


@pytest.mark.parametrize("ref", [
    "slack:C1:123.4", "slack:T1:C1:123.4", "slack:T1:C1:123.4:125.6",
    "email:work:thread:msg", "email:personal:thread:msg", "gvoice:acct:thread:msg",
    "imessage:chat:msg", "sms:acct:chat:msg", "linear:issue:msg", "linkedin:thread:msg",
])
def test_monitor_stamps(db, spawn_fn, monkeypatch, ref):
    monkeypatch.setattr(kbd, "_memory_pressure_level", lambda: "critical")
    stamp = f' \t[customer-origin] {ref} contact=Jane "JJ" Doe'
    plain = kb.create_task(db, title="plain", body=stamp, assignee="main-captain")
    child = kb.create_task(db, title="fix", body=f"{stamp} (inherited from {plain})  ",
                           assignee="engineering", creator_task_id=plain)
    tick(db, spawn_fn)
    assert marks(db, plain) and marks(db, child)


def test_inherited_source_can_be_archived_but_not_missing(db, spawn_fn, monkeypatch):
    monkeypatch.setattr(kbd, "_memory_pressure_level", lambda: "critical")
    archived = _card(db, "old", status="archived")
    child = fix(db, archived)
    missing = fix(db, "t_missing")
    tick(db, spawn_fn)
    assert marks(db, child)
    assert not marks(db, missing)


def test_invalid_monitor_refs(db, spawn_fn, monkeypatch):
    monkeypatch.setattr(kbd, "_memory_pressure_level", lambda: "critical")
    excluded = []
    for ref in ("email:thread:msg", "email:unknown:thread:msg", "slack:X1:msg", "slack:T1:C1:bad:msg"):
        excluded.append(kb.create_task(db, title="bad", assignee="engineering",
                                       body=f"[customer-origin] {ref} contact=Jane Doe"))
    tick(db, spawn_fn)
    assert not any(marks(db, tid) for tid in excluded)


def test_structural_intake_and_lifts(db, spawn_fn, monkeypatch, capsys):
    monkeypatch.setattr(kbd, "_memory_pressure_level", lambda: "critical")
    owner = _card(db, "no header", CAPTAIN, status="review")
    plain = kb.create_task(db, title="plain", assignee="main-captain", body="prefix\n" + LINE)
    child = fix(db, owner, creator_task_id=owner)
    hand = _card(db, "manual", CAPTAIN)
    _mark(db, hand)
    excluded = [_card(db, "customer support"), fix(db, "t_missing")]
    kb.add_comment(db, excluded[0], "autopilot", LINE)
    for text in ("> " + LINE, LINE.replace("slack:", "bad:"), LINE + " (inherited from wrong)",
                 f"```text\n{LINE}\n```", f"  ~~~~\n~~~\n{LINE} (inherited from {owner})\n~~~~"):
        excluded.append(kb.create_task(db, title="bad", assignee="main-captain", body=text))
    excluded.append(kb.create_task(db, title="fleet", assignee="other", body=LINE, creator_task_id=owner))
    for by in ("customer-release-notify", "awaiting-reply"):
        excluded.append(kb.create_task(db, title="skip", assignee=CAPTAIN, body=LINE, created_by=by))
        excluded.append(fix(db, owner, created_by=by))
    tick(db, spawn_fn)
    urgent.clear_mark(db, owner, by="operator")
    tick(db, spawn_fn)
    assert not any(marks(db, tid) for tid in excluded)
    assert len(marks(db, hand)) == 1 and "rule" not in marks(db, hand)[0]
    for tid in (owner, plain, child):
        assert marks(db, tid) == [{"words": SUPPORT["words"], "source": SUPPORT["source"],
                                  "by": "support-rule", "rule": "support"}]
        assert priority(db, tid) == 9999
    urgent.print_mark(kb.list_events(db, plain), str)
    assert "Urgent (support rule) since" in capsys.readouterr().out


def test_full_total_holds_fix_even_with_both_support_slots_free(db, spawn_fn, spawns):
    parent = _running(db, 1, "other")[0]
    child = fix(db, parent)
    # Try the fix alone so the reserved answer slot cannot mask a broken total check.
    tick(db, spawn_fn, max_in_progress=1)
    assert marks(db, child) and not spawns
    answer = _card(db, "answer", CAPTAIN)
    tick(db, spawn_fn, max_in_progress=1)
    assert spawns == [answer]


def test_reopened_fix_marks_count_toward_two_active_fixes(db, spawn_fn, monkeypatch):
    monkeypatch.setattr(kbd, "_memory_pressure_level", lambda: "critical")
    parent = _card(db, "customer", status="done")
    fixes = [fix(db, parent) for _ in range(2)]
    tick(db, spawn_fn)
    for tid in fixes:
        assert marks(db, tid)
        assert kb.block_task(db, tid, reason="waiting")
        assert kb.unblock_task(db, tid)
    third = fix(db, parent)
    tick(db, spawn_fn)
    assert not marks(db, third)
    assert all(len(marks(db, tid)) == 1 for tid in fixes)


def test_two_active_fixes_and_last_slot_for_answer(db, spawn_fn, spawns):
    parent = _running(db, 3, "engineering")[0]
    a, b, c = [fix(db, parent, priority=i) for i in range(3)]
    tick(db, spawn_fn)
    assert spawns == [a] and marks(db, b) and not marks(db, c)
    assert priority(db, c) == 2
    answer = kb.create_task(db, title="intake", body=LINE, assignee="engineering")
    tick(db, spawn_fn)
    assert spawns == [a, answer]
    kb.block_task(db, b, reason="parked")
    tick(db, spawn_fn)
    assert marks(db, c)


def test_in_limit_fixes_do_not_create_manual_headroom(db, spawn_fn, spawns):
    parent = _running(db, 1, "engineering")[0]
    _running(db, 3, CAPTAIN)
    fixes = [fix(db, parent) for _ in range(2)]
    lane = parse_fast_lane({"support": SUPPORT, "urgent": {"max_running": 2}})
    builds = [_card(db, "manual") for _ in range(4)]
    for tid in builds:
        _mark(db, tid)
    expected = fixes + builds[:2]
    assert tick(db, spawn_fn, fast_lane=lane, dry_run=True).fast_lane_spawned == expected
    tick(db, spawn_fn, fast_lane=lane)
    assert spawns == expected
    answers = [_card(db, "answer", CAPTAIN) for _ in range(3)]
    tick(db, spawn_fn, fast_lane=lane)
    assert spawns == expected + answers[:2]


def test_idle_selection_batches_parent_checks_without_write_lock(db):
    from hermes_cli.kanban_support_lane import parse, prepare
    for i in range(200):
        fix(db, f"t_missing{i}")
    statements = []
    db.set_trace_callback(statements.append)
    try:
        lane = prepare(db, parse(SUPPORT), (), dry_run=False)
    finally:
        db.set_trace_callback(None)
    assert not lane.owned
    assert not any(sql.upper().startswith("BEGIN") for sql in statements)
    assert len(statements) < 10


@pytest.mark.parametrize("manual_first", [True, False])
def test_separate_bypass_counts_same_profile(db, spawn_fn, spawns, manual_first):
    _running(db, 3, "engineering")
    lane = parse_fast_lane({"support": SUPPORT, "urgent": {"max_running": 2}})
    for manual in (manual_first, not manual_first):
        for _ in range(3):
            if manual:
                _mark(db, _card(db, "manual"))
            else:
                kb.create_task(db, title="answer", body=LINE, assignee="engineering")
        tick(db, spawn_fn, fast_lane=lane)
    assert len(spawns) == 4
    assert sum("rule" in marks(db, tid)[0] for tid in spawns) == 2


def test_total_only_dry_run_and_freeing_a_slot(db, spawn_fn, spawns):
    ordinary = _running(db, 1, "other")[0]
    answers = [_card(db, "answer", CAPTAIN, priority=i) for i in range(3)]
    _mark(db, answers[1])
    dry = tick(db, spawn_fn, dry_run=True, max_in_progress=1)
    assert dry.fast_lane_spawned == answers[:2] and not marks(db, answers[0])
    assert priority(db, answers[0]) == 0 and not spawns
    tick(db, spawn_fn, max_in_progress=1)
    assert spawns == answers[:2]
    kb.complete_task(db, ordinary, summary="finished")
    tick(db, spawn_fn, max_in_progress=1)
    assert spawns == answers


@pytest.mark.parametrize("guard", ["disk", "respawn", "breaker", "manual", "critical", "claim"])
def test_safety_guards(db, spawn_fn, spawns, monkeypatch, guard):
    from hermes_cli import kanban_db_provider_breaker as breaker
    from hermes_cli import kanban_provider_holds as holds
    target, name, value = {
        "disk": (kbd._kbdg, "hold_card", True),
        "respawn": (kbd, "check_respawn_guard", "active_pr"),
        "breaker": (breaker, "paused", True),
        "manual": (holds, "hold_for_card", {"set_by": "operator"}),
        "critical": (kbd, "_memory_pressure_level", "critical"),
        "claim": (kb, "claim_task", None),
    }[guard]
    monkeypatch.setattr(target, name, lambda *a, **kw: value)
    _card(db, "answer", CAPTAIN)
    tick(db, spawn_fn)
    assert not spawns


def test_elevated_budget_shared_and_answer_before_fix(db, spawn_fn, spawns, monkeypatch):
    from hermes_cli import kanban_provider_holds as holds
    monkeypatch.setattr(holds, "hold_for_card", lambda *a: {"set_by": "claude-pace"})
    monkeypatch.setattr(kbd, "_memory_pressure_level", lambda: "elevated")
    parent = _card(db, "manual")
    _mark(db, parent)
    fix(db, parent)
    answer = _card(db, "answer", CAPTAIN)
    tick(db, spawn_fn, fast_lane=parse_fast_lane({"urgent": {}, "support": SUPPORT}))
    assert spawns == [answer]


def test_support_error_isolated(db, spawn_fn, spawns, monkeypatch, caplog):
    from hermes_cli import kanban_support_lane

    def fail(*args, **kwargs):
        raise RuntimeError("broken selection")

    monkeypatch.setattr(kanban_support_lane, "prepare", fail)
    manual = _card(db, "manual")
    _mark(db, manual)
    ordinary = _card(db, "other")
    result = tick(db, spawn_fn, fast_lane=parse_fast_lane({"urgent": {}, "support": SUPPORT}))
    assert result.fast_lane_spawned == [manual] and spawns == [manual, ordinary]
    assert "support lane failed" in caplog.text


@pytest.mark.parametrize("invalid", [{"words": " "}, {"source": "telegram:a:b"}])
def test_invalid_evidence_warns_once(invalid, caplog):
    assert parse_fast_lane({"support": {**SUPPORT, **invalid}}) is None
    assert parse_fast_lane({"support": {"max_running": 0}}) is None
    assert caplog.text.count("fast_lane.support disabled") == 1


def test_gateway_and_caps_read_support_only(kanban_home, db, spawn_fn, caplog):
    import json
    import logging
    from gateway import kanban_watchers_dispatcher as gateway
    from hermes_cli.config_effective import load_user_config_effective
    from hermes_cli.kanban_caps import caps_snapshot

    path = kanban_home / "config.yaml"
    path.write_text(json.dumps({"kanban": {"fast_lane": {"support": SUPPORT}, "max_spawn": 1}}))
    with caplog.at_level(logging.INFO):
        settings = gateway._resolve_dispatcher_settings(load_user_config_effective(path)["kanban"], kb)
    assert "support=2" in caplog.text
    _running(db, 1, "other")
    _card(db, "answer", CAPTAIN)
    tick(db, spawn_fn, fast_lane=settings.fast_lane, max_spawn=1)
    assert caps_snapshot()["support_lane"].startswith("support lane  1/2")
