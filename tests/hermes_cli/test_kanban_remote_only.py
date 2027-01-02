"""Conditional CPU starts, from the dispatcher through the free reclaim."""
import json
import logging
import subprocess
from unittest.mock import Mock

import pytest

from hermes_cli import kanban_db as kb, kanban_db_dispatch as dispatch, kanban_remote_commands as remote
from hermes_cli.kanban_cpu_guard import CpuGuard, CpuTick
from hermes_cli.kanban_db_run_cap import _attempts
from tests.hermes_cli.test_kanban_cpu_guard import POLICY
from tests.hermes_cli.test_kanban_urgent_lane import _card, _running, _tick

pytest_plugins = ['tests.hermes_cli.test_kanban_urgent_lane']


@pytest.fixture
def board(kanban_home, monkeypatch):
    cfg = dict(enabled=True, profiles=['builder'], prepare='helper', github_token_env='TEST_REMOTE_TOKEN',
               machines=[dict(name='mac', host='h', user='u', max_running=1)])
    monkeypatch.setattr(remote, '_config', lambda: cfg)
    monkeypatch.setenv('HERMES_PROFILE', 'builder')
    with remote.connect_closing() as conn:
        _running(conn, 8, 'busy')
        yield conn, cfg


@pytest.mark.parametrize('lane', ['ready', 'review'])
@pytest.mark.parametrize('idle', [10, 17])
def test_allowance(board, lane, idle, caplog):
    conn, _ = board
    eligible = _card(conn, 'remote', 'builder', priority=10, status=lane)
    ordinary = _card(conn, 'local', status=lane)
    seen = {}

    def spawn(task, workspace):
        mark = kb._latest_event(conn, task.id, 'remote_only', task.current_run_id)
        seen[task.id] = json.loads(mark[0]) if mark else None

    cpu = CpuTick(POLICY, idle)
    _tick(conn, spawn, cpu_tick=cpu)
    assert seen == ({eligible: {'cause': 'cpu'}, ordinary: None} if idle == 17 else {eligible: {'cause': 'cpu'}})
    assert cpu.spent == (idle == 17)
    with caplog.at_level(logging.INFO):
        CpuGuard().finish(cpu, 100, logging.getLogger(__name__))
    assert caplog.messages[-1].endswith(f'running=8 held={int(idle == 10)} remote=1')


def test_remote_admission(board, spawn_fn, spawns, monkeypatch):
    conn, _ = board
    task = _card(conn, 'remote', 'builder')
    _tick(conn, spawn_fn, cpu_tick=CpuTick(POLICY, 10))
    assert spawns == [task]
    card = kb.get_task(conn, task)
    run = card.current_run_id
    assert kb._latest_event(conn, task, 'remote_only', run)
    helper = Mock(return_value=subprocess.CompletedProcess([], 0, '{"cwd":"/remote/work","env":{}}', ''))
    monkeypatch.setattr(subprocess, 'run', helper)
    db = conn.execute('PRAGMA database_list').fetchone()[2]
    params = dict(task_id=task, run_id=run, claim_lock=card.claim_lock)
    assert remote.prepare_run(params, db) is True
    receipt = json.loads(kb._latest_event(conn, task, 'remote_commands', run)[0])
    assert (receipt['machine'], receipt['cwd']) == ('mac', '/remote/work')
    assert remote.prepare_run(params, db) is True
    helper.assert_called_once()
    assert not kb._latest_event(conn, task, 'worker_stopped', run)


@pytest.mark.parametrize('stop_all', [True, False])
def test_wind_down(board, spawn_fn, spawns, monkeypatch, stop_all):
    conn, _ = board
    task = _card(conn, 'remote', 'builder')
    with monkeypatch.context() as patch:
        if not stop_all:
            patch.setattr(dispatch, '_dispatch_profile_allowlist', lambda normalize: frozenset({'support'}))
        _tick(conn, spawn_fn, cpu_tick=CpuTick(POLICY, 10), claims_stopped=lambda: stop_all)
    assert not spawns and not kb._latest_event(conn, task, 'claimed')
    _tick(conn, spawn_fn, cpu_tick=CpuTick(POLICY, 10))
    assert spawns == [task]


def test_watch(board, spawn_fn, spawns):
    conn, cfg = board
    cfg['machines'][0]['max_running'] = 2
    for i in range(2):
        _card(conn, str(i), 'builder')
        _tick(conn, spawn_fn, cpu_tick=CpuTick(POLICY, 10))
    assert len(spawns) == 2

    def violations():
        return [r[0] for r in conn.execute("""SELECT c.task_id FROM task_events c JOIN task_runs r ON r.id=c.run_id
            WHERE c.kind='claimed' AND r.profile='builder' AND NOT EXISTS
            (SELECT 1 FROM task_events m WHERE m.run_id=c.run_id AND m.kind='remote_only')""")]

    assert not violations()
    conn.execute("DELETE FROM task_events WHERE kind='remote_only' AND task_id=?", (spawns[0],))
    assert violations() == spawns[:1]


@pytest.mark.parametrize('pressure,limit', [('critical', 0), ('elevated', 1), ('ok', 2)])
def test_memory(board, spawn_fn, spawns, pressure, limit, monkeypatch):
    conn, cfg = board
    cfg['machines'][0]['max_running'] = 2
    monkeypatch.setattr(dispatch, '_memory_pressure_level', lambda: pressure)
    ids = [_card(conn, str(i), 'builder', priority=3-i) for i in range(3)]
    _tick(conn, spawn_fn, cpu_tick=CpuTick(POLICY, 10))
    assert spawns == ids[:limit]
    if pressure == 'critical':
        monkeypatch.setattr(dispatch, '_memory_pressure_level', lambda: 'ok')
        _tick(conn, spawn_fn, cpu_tick=CpuTick(POLICY, 10))
        assert spawns == ids[:2]


def test_running_and_pending(board, spawn_fn, spawns):
    conn, cfg = board
    cfg['profiles'].append('busy')
    cfg['machines'][0]['max_running'] = 8
    _card(conn, 'local')
    candidate = _card(conn, 'remote', 'builder')
    for placed in (False, True):
        if placed:
            with kb.write_txn(conn):
                for task, run in conn.execute("SELECT id,current_run_id FROM tasks WHERE status='running'"):
                    kb._append_event(conn, task, 'remote_commands', {'machine': 'mac'}, run_id=run)
        _tick(conn, spawn_fn, cpu_tick=CpuTick(POLICY, 10))
        assert not spawns
    cfg['machines'][0]['max_running'] = 9
    _tick(conn, spawn_fn, cpu_tick=CpuTick(POLICY, 10))
    assert spawns == [candidate]


@pytest.mark.parametrize('invalid', [dict(enabled=False), dict(machines=[{}]), dict(profiles=['other']),
                                     dict(profiles='builder'), SystemExit()])
def test_config(board, spawn_fn, spawns, invalid, monkeypatch):
    conn, cfg = board
    candidate = _card(conn, 'remote', 'builder')
    read = Mock(side_effect=[dict(cfg, **invalid) if isinstance(invalid, dict) else invalid, cfg])
    monkeypatch.setattr(remote, '_config', read)
    for expected in ([], [candidate]):
        _tick(conn, spawn_fn, cpu_tick=CpuTick(POLICY, 10))
        assert spawns == expected


def test_retained(board, spawn_fn, spawns):
    conn, cfg = board
    task, = _running(conn, 1, 'builder')
    with kb.write_txn(conn):
        kb._append_event(conn, task, 'remote_commands', dict(machine='kept', keeps_work=True),
                         run_id=kb.get_task(conn, task).current_run_id)
    kb.reclaim_task(conn, task)
    _tick(conn, spawn_fn, cpu_tick=CpuTick(POLICY, 10))
    assert not spawns
    cfg['machines'].append(dict(cfg['machines'][0], name='kept'))
    _tick(conn, spawn_fn, cpu_tick=CpuTick(POLICY, 10))
    assert spawns == [task]


@pytest.mark.parametrize('lane', ['ready', 'review'])
@pytest.mark.parametrize('failure', ['refused', 'timeout', 'exception', 'full', 'disabled'])
def test_free_retry(board, monkeypatch, lane, failure, spawn_fn, spawns):
    conn, cfg = board
    task = _card(conn, 'remote', 'builder' if lane == 'ready' else 'dev', priority=17)
    build = kb.claim_task(conn, task)
    kb.add_comment(conn, task, author='dev', body='Opened https://github.com/example/repo/pull/44')
    conn.execute('UPDATE task_comments SET created_at=created_at-60 WHERE task_id=?', (task,))
    conn.commit()
    assert kb.request_review(conn, task, summary='ready', reviewer='builder' if lane == 'review' else 'reviewer',
                             expected_run_id=build.current_run_id)
    if lane == 'ready':
        review = kb.claim_review_task(conn, task)
        assert kb.request_changes(conn, task, reason='fix tests', expected_run_id=review.current_run_id) == (True, 'builder')
    attempts = list(_attempts(conn, task, 0))
    priority = kb.get_task(conn, task).priority
    claim = (kb.claim_task if lane == 'ready' else kb.claim_review_task)(conn, task)
    run = claim.current_run_id
    with kb.write_txn(conn):
        kb._append_event(conn, task, 'remote_only', {'cause': 'cpu'}, run_id=run)
    if failure == 'disabled':
        cfg['enabled'] = False
    elif failure == 'full':
        cfg['machines'][0]['max_running'] = 0
    elif failure == 'exception':
        monkeypatch.setattr(remote, '_prepare', Mock(side_effect=RuntimeError()))
    helper = Mock(return_value=subprocess.CompletedProcess([], 3, '', 'local'))
    if failure == 'timeout':
        helper.side_effect = subprocess.TimeoutExpired('helper', 1)
    monkeypatch.setattr(subprocess, 'run', helper)
    db = conn.execute('PRAGMA database_list').fetchone()[2]
    params = dict(task_id=task, run_id=run, claim_lock=claim.claim_lock)
    assert remote.prepare_run(params, db) is False
    receipt = json.loads(kb._latest_event(conn, task, 'remote_commands', run)[0])
    assert receipt['machine'] is None and receipt['reason']
    monkeypatch.setattr(kb, '_pid_alive', lambda pid: False)
    conn.execute('UPDATE tasks SET worker_pid=70001, started_at=started_at-120 WHERE id=?', (task,))
    conn.commit()
    dispatch.detect_crashed_workers(conn)
    card = kb.get_task(conn, task)
    assert card.status == lane and card.consecutive_failures == 0
    assert card.priority == priority and card.current_run_id is None and card.claim_lock is None
    assert list(_attempts(conn, task, 0)) == attempts
    assert kb._latest_event(conn, task, 'reclaimed', run)
    cfg['enabled'] = True
    cfg['machines'][0]['max_running'] = 1
    _tick(conn, spawn_fn, cpu_tick=CpuTick(POLICY, 10))
    # Losing the place asked no machine, so the freed place is offered again even during a hold.
    assert spawns == ([task] if failure == 'full' else [])
    if failure == 'full':
        return
    _tick(conn, spawn_fn)
    assert spawns == [task]
    assert remote.prepare_run(dict(params, run_id=kb.get_task(conn, task).current_run_id), db)


def test_mark_required(board, spawn_fn, spawns):
    conn, _ = board
    task = _card(conn, 'remote', 'builder')
    conn.execute("""CREATE TRIGGER deny_mark BEFORE INSERT ON task_events WHEN NEW.kind='remote_only'
                    BEGIN SELECT RAISE(ABORT, 'no mark'); END""")
    _tick(conn, spawn_fn, cpu_tick=CpuTick(POLICY, 10))
    assert not spawns and kb.get_task(conn, task).status == 'ready'
    assert kb._latest_event(conn, task, 'claimed')
    assert 'remote_only mark: no mark' in kb.get_task(conn, task).last_failure_error
