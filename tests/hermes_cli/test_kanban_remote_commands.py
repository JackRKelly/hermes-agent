import json
import subprocess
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
    assert latest(conn, one) == dict(machine='mac', host='h', user='u', cwd='/work', env={'LABEL': 'a b'})
    policy = {'terminal_json': '{}'}
    remote.bind_remote(conn, two, policy)
    assert policy['terminal_json'] == '{}'
    remote.bind_remote(conn, one, policy)
    assert json.loads(policy['terminal_json'])['TERMINAL_SSH_SYNC_FILES'] == 'false'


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
