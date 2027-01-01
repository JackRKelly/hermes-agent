"""Exercise the worker and finalizer against the same real, isolated claims."""
import logging
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from agent.turn_finalizer import _record_kanban_budget_exhausted
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_dispatch as kbd
from hermes_cli.kanban_db_dispatch_caps import parse_fast_lane
from tests.hermes_cli.test_kanban_support_lane import SUPPORT, marks, tick
from tests.hermes_cli.test_kanban_approved_send_lane import _send
from tests.hermes_cli.test_kanban_urgent_lane import _mark, _running
from tests.tools.test_action_item_carry import EMAIL
from tests.tools.test_action_item_tools import as_worker, call

pytest_plugins = ['tests.hermes_cli.test_kanban_urgent_lane']
OWNER = 'main-captain'
LANE = parse_fast_lane({'support': SUPPORT, 'created_by': ['email-monitor'],
                        'reply_only': True, 'max_running': 1})


@pytest.fixture
def db(kanban_home, monkeypatch):
    monkeypatch.setattr(kbd, '_memory_pressure_level', lambda: 'normal')
    with kbc.connect_closing() as conn:
        yield conn


def draft(db, customer=False):
    key = 'email:work:thread:msg'
    stamp = f'[customer-origin] {key} contact=Jane Doe\n' if customer else ''
    return kb.create_task(db, title='reply', assignee=OWNER, created_by='email-monitor',
                          idempotency_key=key, model_override='sonnet', body=f'{stamp}[reply-draft] {key}\ntext')


def start(db, monkeypatch, spawn_fn, *, customer=False):
    tid = draft(db, customer)
    tick(db, spawn_fn, fast_lane=LANE)
    run = kb.latest_run(db, tid)
    assert any(e.kind == 'claimed' and e.payload.get('reply_draft') for e in kb.list_events(db, tid))
    with kb.write_txn(db):
        kb._append_event(db, tid, 'owner_admitted', run_id=run.id)
    as_worker(monkeypatch, OWNER, tid, run.id)
    return tid


def exhaust(tid):
    _record_kanban_budget_exhausted(tid, 12, 12, logging.getLogger(__name__))


WIND_DOWN = 'kanban:\n  dispatch_profiles: [default]\n'
LANES = parse_fast_lane({'support': SUPPORT, 'urgent': {}, 'approved_sends': {},
                         'created_by': ['email-monitor'], 'reply_only': True})


def test_missing_profile_lookup_preserves_dispatch(db, monkeypatch, spawn_fn, spawns):
    monkeypatch.setattr(kbd, '_profile_exists_fn', lambda **kwargs: None)
    tid = kb.create_task(db, title='normal', assignee=OWNER)
    tick(db, spawn_fn)
    assert spawns == [tid]


@pytest.mark.parametrize('invalid', ['worker', 'header'])
def test_wind_down_rechecks_handoff(db, kanban_home, monkeypatch, spawn_fn, spawns, invalid):
    (kanban_home / 'config.yaml').write_text(WIND_DOWN)
    with monkeypatch.context() as creator:
        if invalid == 'worker':
            creator.setenv('HERMES_KANBAN_TASK', 't_worker')
        tid = draft(db)
    # Seed the outcome directly: the reserved lane would never pick a worker copy.
    with kb.write_txn(db):
        db.execute("INSERT INTO task_runs(task_id, status, started_at, ended_at, outcome) "
                   "VALUES (?, 'released', 1, 2, 'reply_handoff')", (tid,))
        if invalid == 'header':
            db.execute("UPDATE tasks SET body='not a draft' WHERE id=?", (tid,))
    result = tick(db, spawn_fn, fast_lane=LANE)
    assert tid in result.skipped_nonspawnable
    assert not spawns


@pytest.mark.parametrize('before_draft', [True, False])
def test_wind_down_keeps_reply_through_handoff(db, kanban_home, monkeypatch, spawn_fn, before_draft):
    if before_draft:
        (kanban_home / 'config.yaml').write_text(WIND_DOWN)
    tid = start(db, monkeypatch, spawn_fn)
    exhaust(tid)
    run = kb.latest_run(db, tid)
    assert run and run.outcome == 'reply_handoff'
    if not before_draft:
        (kanban_home / 'config.yaml').write_text(WIND_DOWN)
    tick(db, spawn_fn, fast_lane=LANE)
    events = kb.list_events(db, tid)
    assert not any(e.kind == 'skipped_nonspawnable' for e in events)
    assert [bool((e.payload or {}).get('reply_draft')) for e in events if e.kind == 'claimed'] == [True, False]


def test_wind_down_only_approved_send_passes(db, kanban_home, monkeypatch, spawn_fn, spawns):
    (kanban_home / 'config.yaml').write_text(WIND_DOWN)
    send = _send(db, assignee='support-captain')
    normal = kb.create_task(db, title='normal', assignee=OWNER)
    support = kb.create_task(db, title='support', assignee='support-captain')
    urgent = kb.create_task(db, title='urgent', assignee=OWNER)
    _mark(db, urgent)
    with monkeypatch.context() as worker:
        worker.setenv('HERMES_KANBAN_TASK', normal)
        forged = draft(db)
    result = tick(db, spawn_fn, fast_lane=LANES)
    assert spawns == [send]
    assert {normal, support, urgent, forged} <= set(result.skipped_nonspawnable)


@pytest.mark.parametrize('guard', ['[]', 'null', '[" ", "bad/name", null]', 'unreadable',
                                   'missing', 'stopped', 'off'])
def test_wind_down_still_holds_both_lanes(db, kanban_home, monkeypatch, spawn_fn, spawns, guard):
    from hermes_cli import config_effective, profiles

    reply = draft(db)
    send = _send(db, assignee='support-captain')
    value = guard if guard.startswith('[') or guard == 'null' else '[default]'
    (kanban_home / 'config.yaml').write_text(f'kanban:\n  dispatch_profiles: {value}\n')
    if guard == 'unreadable':
        def fail(**kwargs):
            raise OSError('unreadable')
        monkeypatch.setattr(config_effective, 'load_user_config_effective', fail)
    if guard == 'missing':
        monkeypatch.setattr(profiles, 'profile_exists', lambda name: False)
    result = tick(db, spawn_fn, fast_lane=None if guard == 'off' else LANES,
                  claims_stopped=lambda: guard == 'stopped')
    assert not spawns
    for tid in (reply, send):
        task = kb.get_task(db, tid)
        assert task and task.status == 'ready'
    assert set(result.skipped_nonspawnable) == (set() if guard == 'stopped' else {reply, send})


def test_block_then_normal_run(db, monkeypatch, spawn_fn):
    tid = start(db, monkeypatch, spawn_fn)
    reason = 'Promise refused, need to revise the draft'
    assert call('kanban_block', reason=reason)['status'] == 'ready'
    assert reason in kb.build_worker_context(db, tid)
    assert not any(e.kind == 'blocked' for e in kb.list_events(db, tid))
    tick(db, spawn_fn, fast_lane=LANE)
    first, second = [e for e in kb.list_events(db, tid) if e.kind == 'claimed']
    assert not second.payload.get('reply_draft') and not marks(db, tid)
    exhaust(tid)  # late exit from the first worker must not close the second claim
    assert kb.get_task(db, tid).current_run_id == second.run_id != first.run_id
    as_worker(monkeypatch, OWNER, tid, second.run_id)
    assert call('kanban_block', reason='Still stuck')['status'] == 'blocked'
    assert [e.run_id for e in kb.list_events(db, tid) if e.kind == 'blocked'] == [second.run_id]


def test_send_park_wins_over_late_exit(db, monkeypatch, spawn_fn):
    tid = start(db, monkeypatch, spawn_fn)
    assert call('action_item_add', **EMAIL)['ok']
    before = kb.list_events(db, tid)
    assert any(e.kind == 'blocked' and '[awaiting-approval:' in e.payload['reason'] for e in before)
    exhaust(tid)
    assert kb.get_task(db, tid).status == 'blocked'
    assert kb.list_events(db, tid) == before


@pytest.mark.parametrize('block', [False, True])
def test_last_turn_and_next_crash(db, monkeypatch, spawn_fn, block):
    tid = start(db, monkeypatch, spawn_fn)
    if block:
        assert call('kanban_block', reason='Stuck')['ok']
    exhaust(tid)
    assert kb.get_task(db, tid).status == 'ready'
    assert [e.kind for e in kb.list_events(db, tid) if e.kind in ('reply_handoff', 'timed_out', 'blocked')] == ['reply_handoff']
    assert kb.claim_task(db, tid)
    assert not kbd._record_task_failure(db, tid, 'crash', outcome='crashed', release_claim=True, end_run=True)
    assert kb.get_task(db, tid).consecutive_failures == 1
    assert kb.get_task(db, tid).status == 'ready'


def test_support_claim_once_past_caps(db, monkeypatch, spawn_fn, spawns):
    _running(db, 3, OWNER)
    _running(db, 13, 'engineering')
    tid = start(db, monkeypatch, spawn_fn, customer=True)
    assert call('kanban_block', reason='Stuck')['ok']
    barrier = Barrier(2)

    def dispatch(_):
        with kbc.connect_closing() as conn:
            barrier.wait(timeout=10)
            tick(conn, spawn_fn, fast_lane=LANE, max_spawn=16)

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(dispatch, range(2)))
    assert spawns == [tid, tid]
    assert marks(db, tid)[-1]['rule'] == 'support'
    assert [bool(e.payload.get('reply_draft')) for e in kb.list_events(db, tid) if e.kind == 'claimed'] == [True, False]
