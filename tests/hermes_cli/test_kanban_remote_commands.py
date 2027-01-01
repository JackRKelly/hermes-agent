import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from hermes_cli import kanban_remote_commands as remote
from hermes_cli import kanban_db as kb


@pytest.fixture
def board(tmp_path, monkeypatch):
    for name in ('HERMES_KANBAN_DB', 'HERMES_KANBAN_BOARD', 'HERMES_DELEGATED_CHILD'):
        monkeypatch.delenv(name, raising=False)
    for name in ('HERMES_KANBAN_HOME', 'HERMES_HOME', 'HOME'):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv('HERMES_PROFILE', 'review')
    monkeypatch.setattr(remote, 'get_default_hermes_root', lambda: tmp_path)
    kb.create_board('owned')
    cfg = dict(enabled=True, profiles=['review'], prepare='helper', github_token_env='TEST_REMOTE_TOKEN',
               machines=[dict(name='mac', host='h', user='u', max_running=1)])
    (tmp_path / 'config.yaml').write_text(json.dumps({'kanban': {'remote_commands': cfg}}))
    with remote.connect_closing(board='owned') as conn:
        db = conn.execute('PRAGMA database_list').fetchone()[2]
        runs = []
        for title in ('one', 'two'):
            task = kb.create_task(conn, title=title, assignee='review', body='test')
            kb.recompute_ready(conn)
            runs.append(dict(task_id=task, run_id=kb.claim_task(conn, task).current_run_id))
        yield conn, db, runs


def latest(conn, run):
    return json.loads(kb._latest_event(conn, run['task_id'], 'remote_commands', run['run_id'])[0])


def test_managed_tool_uses_submitter_placement(board, tmp_path, monkeypatch):
    from tests.gateway.test_managed_turn_contract import assignment
    conn, db, (run, _) = board
    frame, _ = assignment(tmp_path, monkeypatch)
    task = kb.get_task(conn, run['task_id'])
    assert task
    context = dict(run, db=db, board='owned', profile='review', workspace=str(tmp_path), workspaces_root=str(tmp_path),
                   claim_lock=task.claim_lock, branch=None, tenant=None, goal_mode=False,
                   max_runtime_seconds=None, skills=[], context='test')
    frame.update(ignore_user_config=False, api_key='fixture')
    frame['policy'].update(source='kanban', platform='cli', ignore_user_config=False, config_json='{}',
                           kanban_json=json.dumps(context))
    with monkeypatch.context() as m:
        m.setattr(subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess(a, 0, '{"cwd":"/work","env":{}}'))
        remote.prepare_run(run, db)
    # Bind before runtime imports, just as in a fresh exec. DirectSDK hands standard
    # function calls to Hermes; intercept only at terminal backend acquisition.
    child = subprocess.run([sys.executable, '-c', '''
import json, sys
from agent.managed_worker import bind_worker_policy
frame = json.load(sys.stdin)
bind_worker_policy(frame)
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from pytest import MonkeyPatch
from tests.gateway.test_managed_worker_route_key import _execute
from tests.agent.test_sequential_tool_timeout import _make_agent, _tool_call
from tools.terminal_scope import terminal_env
seen = []
def acquire(plan, task_id):
    seen.append((plan.env_type, plan.cwd, terminal_env('TERMINAL_SSH_TOKEN_NAME')))
    raise RuntimeError('stop before connecting')
agent = _make_agent(Path(frame['home']))
def turn():
    call = _tool_call('one')
    call.function.name = 'terminal'
    call.function.arguments = json.dumps({'command': 'hostname'})
    with patch('tools.terminal_tool._acquire_env', acquire):
        agent._execute_tool_calls_sequential(SimpleNamespace(tool_calls=[call]), [], 'sid')
_execute(frame, MonkeyPatch(), turn=turn)
assert seen == [('ssh', '/work', 'TEST_REMOTE_TOKEN')], seen
'''], input=json.dumps(frame), text=True, capture_output=True, timeout=60, check=False)
    assert child.returncode == 0, child.stderr


@pytest.mark.parametrize('cfg', [{}, {'enabled': False}, {'enabled': True, 'profiles': ['other']}])
def test_local_default(board, monkeypatch, cfg):
    conn, db, (run, _) = board
    monkeypatch.setattr(remote, '_config', lambda: cfg)
    remote.prepare_run(run, db)
    policy = {'terminal_json': '{ }'}
    remote.bind_remote(conn, run, policy)
    assert policy == {'terminal_json': '{ }'}
    assert not conn.execute("SELECT 1 FROM task_events WHERE kind='remote_commands'").fetchone()


def test_reservation_retry_and_binding(board, monkeypatch):
    conn, db, (one, two) = board
    entered, finish = Event(), Event()
    calls = []
    def prepare(argv, **kwargs):
        calls.append(argv)
        entered.set()
        assert finish.wait(10)
        return subprocess.CompletedProcess(argv, 0, json.dumps(dict(cwd='/work', env={'LABEL': 'a b'})))
    monkeypatch.setattr(subprocess, 'run', prepare)
    with ThreadPoolExecutor() as pool:
        future = pool.submit(remote.prepare_run, one, db)
        try:
            assert entered.wait(5)
            remote.prepare_run(two, db)
            assert latest(conn, two)['machine'] is None
        finally:
            finish.set()
        future.result()
    remote.prepare_run(one, db)
    assert len(calls) == 1
    assert latest(conn, one) == dict(machine='mac', host='h', user='u', cwd='/work', env={'LABEL': 'a b'},
                                     github_token_env='TEST_REMOTE_TOKEN')
    policy = {'terminal_json': '{}'}
    remote.bind_remote(conn, two, policy)
    assert policy['terminal_json'] == '{}'
    remote.bind_remote(conn, one, policy)
    assert json.loads(policy['terminal_json'])['TERMINAL_SSH_SYNC_FILES'] == 'false'


def test_old_placement_records_local_fallback(board):
    conn, _, (run, _) = board
    with kb.write_txn(conn):
        kb._append_event(conn, run['task_id'], 'remote_commands', dict(machine='mac', host='h', user='u', cwd='/w', env={}),
                         run_id=run['run_id'])
    policy = {'terminal_json': '{}'}
    remote.bind_remote(conn, run, policy)
    assert policy['terminal_json'] == '{}'
    assert latest(conn, run) == {'machine': None, 'reason': 'local: bind failed (missing github_token_env)'}


@pytest.mark.parametrize('code,output', [(3, ''), (1, ''), (0, '{'), (0, '{}'), (0, '{"cwd":"/w","env":{"GH_TOKEN":"dummy"}}'), (None, '')])
def test_failed_prepare_releases_place(board, monkeypatch, code, output):
    conn, db, (one, two) = board
    def prepare(argv, **kwargs):
        if code is None:
            raise subprocess.TimeoutExpired(argv, kwargs['timeout'])
        return subprocess.CompletedProcess(argv, code, output, 'not eligible')
    monkeypatch.setattr(subprocess, 'run', prepare)
    for run in (one, two):
        remote.prepare_run(run, db)
        result = latest(conn, run)
        assert result['machine'] is None and result['reason'] != 'no free place'
        if code == 3:
            assert result['reason'] == 'not eligible'
    assert not conn.execute("SELECT 1 FROM task_events WHERE payload LIKE '%dummy%'").fetchone()
