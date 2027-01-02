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
        if argv[0] == 'ssh':
            return subprocess.CompletedProcess(argv, 0)
        name = json.loads(argv[argv.index('--machine') + 1])['name']
        calls.append((name, timeout, '--returning' in argv))
        code, reason = respond(name, timeout)
        return subprocess.CompletedProcess(argv, code, '{"cwd":"/work","env":{},"keeps_work":true}', reason)

    monkeypatch.setattr(subprocess, 'run', helper)
    return calls


@pytest.mark.parametrize('code', [5, remote.CONNECTION_EXIT, 1, None, 6])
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
    # The fake SSH probe answers: only exit 5 pauses on its own, a broken link (7) needs a failed probe.
    assert latest(conn, one).get('unavailable', []) == (['mac'] if code == 5 else [])
    if code == 6:
        assert latest(conn, one)['skipped'] == {'mac': 'wrong platform'}
    assert not kb._latest_event(conn, one['task_id'], 'worker_stopped', one['run_id'])


def _run_exit(board, fleet, monkeypatch, code, answers, left=4.0):
    """Place one remote-only card whose only machine's helper exits `code` with `left` seconds of share left."""
    conn, db, (one, _) = board
    fleet.pop()
    monkeypatch.setenv('TEST_REMOTE_TOKEN', 'private-value')
    monkeypatch.setattr(remote, 'time', SimpleNamespace(monotonic=lambda: 0, time=remote.time.time))
    probes = []

    def run(argv, timeout, **kwargs):
        if argv[0] == 'ssh':
            probes.append((argv[-2:], timeout))
            return subprocess.CompletedProcess(argv, 0 if answers else 255)
        remote.time.monotonic = lambda: 90 - left
        return subprocess.CompletedProcess(argv, code, '', 'private-value' if answers else 'offline')

    monkeypatch.setattr(subprocess, 'run', run)
    with kb.write_txn(conn):
        kb._append_event(conn, one['task_id'], 'remote_only', {}, run_id=one['run_id'])
    assert not remote._place(dict(one, claim_lock='lock'), db)
    return latest(conn, one), ('mac' in remote.remote_places(conn).paused), probes


@pytest.mark.parametrize('answers', [True, False])
def test_connection_failure_checks_host_before_pause(board, fleet, monkeypatch, answers):
    result, paused, probes = _run_exit(board, fleet, monkeypatch, remote.CONNECTION_EXIT, answers)
    assert paused is not answers
    assert result['machine'] is None and result['retry_timeouts'] == ['mac']
    assert result['reason'] == ('prepare failed' if answers else 'offline')
    assert probes == [(['u@h', 'true'], 4.0)]


def test_unavailable_exit_pauses_even_when_host_answers(board, fleet, monkeypatch):
    # Exit 5 covers disk, SSD budget and config: ssh answering says nothing about those.
    result, paused, probes = _run_exit(board, fleet, monkeypatch, 5, True)
    assert paused and probes == [] and result['retry_timeouts'] == ['mac']


def test_connection_failure_without_time_to_probe_does_not_pause(board, fleet, monkeypatch):
    result, paused, probes = _run_exit(board, fleet, monkeypatch, remote.CONNECTION_EXIT, False, left=1.0)
    assert not paused and probes == [] and result['retry_timeouts'] == ['mac']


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
    # One more try after the pause, like a timeout: a single exit 5 must not strand retained work.
    assert latest(conn, retry) == {'machine': 'pc', 'keeps_work': True, 'reason': 'prepare failed', 'unavailable': ['pc'], 'retry_timeouts': ['pc']}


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
