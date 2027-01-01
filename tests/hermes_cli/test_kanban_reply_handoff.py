"""Exercise the worker and finalizer against the same real, isolated claims."""
import logging
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from agent.turn_finalizer import _record_kanban_budget_exhausted
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_dispatch as kbd
from hermes_cli.kanban_db_dispatch_caps import parse_fast_lane
from tests.hermes_cli.test_kanban_support_lane import SUPPORT, marks, tick
from tests.hermes_cli.test_kanban_urgent_lane import _running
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


def start(db, monkeypatch, spawn_fn, *, customer=False):
    key = 'email:work:thread:msg'
    stamp = f'[customer-origin] {key} contact=Jane Doe\n' if customer else ''
    tid = kb.create_task(db, title='reply', assignee=OWNER, created_by='email-monitor',
                         idempotency_key=key, model_override='sonnet', body=f'{stamp}[reply-draft] {key}\ntext')
    tick(db, spawn_fn, fast_lane=LANE)
    run = kb.latest_run(db, tid)
    assert any(e.kind == 'claimed' and e.payload.get('reply_draft') for e in kb.list_events(db, tid))
    with kb.write_txn(db):
        kb._append_event(db, tid, 'owner_admitted', run_id=run.id)
    as_worker(monkeypatch, OWNER, tid, run.id)
    return tid


def exhaust(tid):
    _record_kanban_budget_exhausted(tid, 12, 12, logging.getLogger(__name__))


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
