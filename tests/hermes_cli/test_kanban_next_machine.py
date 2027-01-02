"""Exercise placement with real reservations and a fake prepare executable."""
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb, kanban_remote_commands as remote
from tests.hermes_cli.test_kanban_remote_commands import latest

pytest_plugins = ['tests.hermes_cli.test_kanban_remote_commands']


@pytest.fixture
def fleet(board, monkeypatch):
    cfg = remote._config()
    cfg['machines'].append(dict(name='pc', host='p', user='u', max_running=1))
    monkeypatch.setattr(remote, '_config', lambda: cfg)
    return cfg['machines']


def _fake(monkeypatch, respond):
    calls = []

    def helper(argv, timeout, **kwargs):
        name = json.loads(argv[argv.index('--machine') + 1])['name']
        calls.append((name, timeout, '--returning' in argv))
        code, reason = respond(name, timeout)
        return subprocess.CompletedProcess(argv, code, '{"cwd":"/work","env":{},"keeps_work":true}', reason)

    monkeypatch.setattr(subprocess, 'run', helper)
    return calls


@pytest.mark.parametrize('code', [5, 1, None, 6])
def test_next_machine(board, fleet, monkeypatch, code):
    conn, db, (one, _) = board
    now = [0.0]
    monkeypatch.setattr(remote, 'time', SimpleNamespace(monotonic=lambda: now[0]))

    def respond(name, timeout):
        if name == 'mac' and code is None:
            now[0] += timeout
            raise subprocess.TimeoutExpired('helper', timeout)
        return (code, 'wrong platform\nmore' if code == 6 else 'offline') if name == 'mac' else (0, '')

    calls = _fake(monkeypatch, respond)
    with kb.write_txn(conn):
        kb._append_event(conn, one['task_id'], 'remote_only', {}, run_id=one['run_id'])
    assert remote._place(dict(one, claim_lock='lock'), db)
    assert [name for name, *_ in calls] == ['mac', 'pc']
    assert 0 < calls[1][1] <= 90 - now[0]
    assert latest(conn, one)['cwd'] == '/work'
    assert latest(conn, one)['machine'] == 'pc'
    assert latest(conn, one).get('unavailable', []) == (['mac'] if code in (5, None) else [])
    if code == 6:
        assert latest(conn, one)['skipped'] == {'mac': 'wrong platform'}
    assert not kb._latest_event(conn, one['task_id'], 'worker_stopped', one['run_id'])


@pytest.mark.parametrize('marked', [False, True])
def test_all_refuse(board, fleet, monkeypatch, marked):
    conn, db, (one, _) = board
    if marked:
        with kb.write_txn(conn):
            kb._append_event(conn, one['task_id'], 'remote_only', {}, run_id=one['run_id'])
    calls = _fake(monkeypatch, lambda name, _: (5, 'disk' * 100 if name == 'mac' else 'offline'))
    assert remote._place(dict(one, claim_lock='lock'), db) is not marked
    assert [name for name, *_ in calls] == ['mac', 'pc']
    result = latest(conn, one)
    assert result['machine'] is None and 'cwd' not in result
    assert len(result['reason']) <= 240 and 'mac: disk' in result['reason'] and 'pc: offline' in result['reason']
    assert bool(kb._latest_event(conn, one['task_id'], 'worker_stopped', one['run_id'])) is marked


def test_largest_share_then_card_veto(board, fleet, monkeypatch):
    conn, db, (one, two) = board
    fleet[1]['max_running'] = 3
    # Equal shares (1 of 1 free on mac, 3 of 3 on pc): config order decides, so mac goes first.
    assert remote.remote_places(conn).used == {'mac': 1, 'pc': 1}
    calls = _fake(monkeypatch, lambda *_: (3, 'local only'))
    assert remote._place(one, db)
    assert [name for name, *_ in calls] == ['mac']
    assert latest(conn, one) == {'machine': None, 'reason': 'local only'}
    fleet.pop()
    assert remote._place(two, db)
    assert calls[-1][0] == 'mac' and calls[-1][1] > 80
    assert latest(conn, two) == latest(conn, one)


def test_retained_after_retry(board, fleet, monkeypatch):
    conn, db, (one, _) = board
    calls = _fake(monkeypatch, lambda name, _: (5 if name == 'mac' else 0, 'disk'))
    assert remote._place(one, db)
    assert latest(conn, one)['keeps_work']
    kb.block_task(conn, one['task_id'], reason='pause')
    kb.unblock_task(conn, one['task_id'])
    run = kb.claim_task(conn, one['task_id'])
    assert run is not None
    retry = dict(one, run_id=run.current_run_id, claim_lock=run.claim_lock)
    returning_calls = _fake(monkeypatch, lambda *_: (5, 'offline'))
    assert not remote._place(retry, db)
    assert len(calls) == 2 and [(n, returning) for n, _, returning in returning_calls] == [('pc', True)]
    assert latest(conn, retry) == {'machine': 'pc', 'keeps_work': True, 'reason': 'prepare failed', 'unavailable': ['pc']}


def test_concurrent_profile_reservations(board, fleet, monkeypatch):
    conn, db, (one, two) = board
    fleet.pop()
    fleet[0].update(max_running=3, max_running_by_profile={'review': 1})
    entered, finish = Event(), Event()

    def respond(name, timeout):
        if not entered.is_set():
            entered.set()
            finish.wait(10)
        return 0, ''

    calls = _fake(monkeypatch, respond)
    with ThreadPoolExecutor() as pool:
        future = pool.submit(remote._place, one, db)
        try:
            assert entered.wait(5)
            assert remote._place(two, db)
            assert latest(conn, two)['machine'] is None
            assert len(calls) == 1
        finally:
            finish.set()
        assert future.result() and latest(conn, one)['machine'] == 'mac'


def test_concurrent_retry_releases_first_slot(board, fleet, monkeypatch):
    conn, db, (one, two) = board
    entered, finish = Event(), Event()

    def respond(name, timeout):
        if name == 'pc':
            entered.set()
            finish.wait(10)
        return (5 if name == 'mac' else 0, 'offline')

    calls = _fake(monkeypatch, respond)
    with ThreadPoolExecutor() as pool:
        future = pool.submit(remote._place, one, db)
        future.add_done_callback(lambda _: entered.set())
        try:
            assert entered.wait(5)
            assert latest(conn, one)['machine'] == 'pc'
            assert remote._place(two, db)
            assert latest(conn, two)['machine'] is None
            assert [name for name, *_ in calls] == ['mac', 'pc', 'mac']
        finally:
            finish.set()
        assert future.result()


def test_returning_failure_names_the_helper_line(board, fleet, monkeypatch):
    conn, db, (one, _) = board
    _fake(monkeypatch, lambda name, _: (5 if name == 'mac' else 0, 'disk'))
    assert remote._place(one, db)
    kb.block_task(conn, one['task_id'], reason='pause')
    kb.unblock_task(conn, one['task_id'])
    run = kb.claim_task(conn, one['task_id'])
    retry = dict(one, run_id=run.current_run_id, claim_lock=run.claim_lock)
    _fake(monkeypatch, lambda *_: (4, '  branch far behind dev\nmore\n'))
    assert not remote._place(retry, db)
    assert latest(conn, retry) == {'machine': 'pc', 'keeps_work': True, 'reason': 'prepare failed: branch far behind dev'}


def _prepare_reason(fleet, monkeypatch, code, stderr, flags):
    monkeypatch.setattr(subprocess, 'run', lambda argv, **_: subprocess.CompletedProcess(argv, code, '', stderr))
    return remote._prepare(remote._config(), fleet[0], 't', 1, 1e12, list(flags)).reason


@pytest.mark.parametrize('code,stderr,flags,expected', [
    (4, 'x' * 300, ('--returning',), 'prepare failed: ' + 'x' * 240),
    (4, '', ('--returning',), 'prepare failed'),
    (1, 'Traceback (most recent call last):\n  File "/x/y.py"', ('--returning',), 'prepare failed'),
    # The caller words a --no-place stop itself ("waiting for a place on <machine>").
    (4, 'ignored', ('--returning', '--no-place'), 'prepare failed'),
    # A first placement (no flags) keeps its plain reason.
    (4, 'ignored', (), 'prepare failed'),
])
def test_returning_failure_reason(fleet, monkeypatch, code, stderr, flags, expected):
    assert _prepare_reason(fleet, monkeypatch, code, stderr, flags) == expected


def test_returning_failure_never_echoes_the_credential(fleet, monkeypatch):
    monkeypatch.setenv('TEST_REMOTE_TOKEN', 'sekrit-value')
    assert _prepare_reason(fleet, monkeypatch, 4, 'leaked sekrit-value here', ('--returning',)) == 'prepare failed'
