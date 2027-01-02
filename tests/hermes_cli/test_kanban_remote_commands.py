import json
import os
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


def _frame(board, tmp_path, monkeypatch):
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
    return frame


def test_managed_tool_uses_submitter_placement(board, tmp_path, monkeypatch):
    _, db, (run, _) = board
    frame = _frame(board, tmp_path, monkeypatch)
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


def _sweep(conn, run, monkeypatch):
    from hermes_cli import kanban_db_dispatch as dispatch
    monkeypatch.setenv('HERMES_KANBAN_CRASH_GRACE_SECONDS', '0')
    monkeypatch.setattr(kb, '_pid_alive', lambda pid: False)
    conn.execute('UPDATE tasks SET worker_pid=70001, started_at=started_at-120 WHERE id=?', (run['task_id'],))
    conn.commit()
    dispatch.detect_crashed_workers(conn)
    task = kb.get_task(conn, run['task_id'])
    assert task and task.status == 'ready' and task.consecutive_failures == 0, task
    assert kb._latest_event(conn, task.id, 'reclaimed', run['run_id'])


@pytest.mark.parametrize('review_enabled', [False, True])
def test_retained_work_survives_review(board, monkeypatch, review_enabled):
    conn, db, _ = board
    task = kb.create_task(conn, title='build', assignee='builder', body='test')
    kb.recompute_ready(conn)
    cfg = remote._config()
    cfg['profiles'] = ['builder', 'review'] if review_enabled else ['builder']
    monkeypatch.setattr(remote, '_config', lambda: cfg)
    calls = []

    def helper(argv, **kwargs):
        calls.append((os.environ['HERMES_PROFILE'], '--returning' in argv))
        if os.environ['HERMES_PROFILE'] == 'review':
            return subprocess.CompletedProcess(argv, 3, '', 'local review')
        return subprocess.CompletedProcess(argv, 0, '{"cwd":"/work","env":{},"keeps_work":true}')

    def start(claim):
        assert claim
        monkeypatch.setenv('HERMES_PROFILE', claim.assignee)
        assert remote.prepare_run(dict(task_id=task, run_id=claim.current_run_id, claim_lock=claim.claim_lock), db)

    monkeypatch.setattr(subprocess, 'run', helper)
    start(kb.claim_task(conn, task))
    assert kb.request_review(conn, task, reviewer='review', summary='built')
    start(kb.claim_review_task(conn, task))
    assert calls == [('builder', False)] + ([('review', False)] if review_enabled else [])
    assert kb.request_changes(conn, task, reason='revise') == (True, 'builder')
    start(kb.claim_task(conn, task))
    assert calls[-1] == ('builder', True)


def _operational_error(message, code):
    import sqlite3
    exc = sqlite3.OperationalError(message)
    exc.sqlite_errorcode = code
    return exc


def test_locked_board_before_placement(board, monkeypatch):
    import sqlite3
    from unittest.mock import Mock
    conn, db, (run, _) = board
    locked = _operational_error('database is locked', sqlite3.SQLITE_BUSY)
    connect = Mock(side_effect=[locked, remote.connect_closing(board='owned')])
    monkeypatch.setattr(remote, 'connect_closing', connect)
    monkeypatch.setattr(remote, '_config', dict)
    claim = kb.get_task(conn, run['task_id'])
    assert claim
    assert not remote.prepare_run(dict(run, claim_lock=claim.claim_lock), db)
    _sweep(conn, run, monkeypatch)


def test_non_lock_board_error_is_not_a_free_requeue(board, monkeypatch):
    import sqlite3
    conn, db, (run, _) = board
    broken = _operational_error('no such column: r.profile', sqlite3.SQLITE_ERROR)
    monkeypatch.setattr(remote, '_place', lambda *a: (_ for _ in ()).throw(broken))
    with pytest.raises(sqlite3.OperationalError):
        remote.prepare_run(run, db)
    assert not conn.execute("SELECT 1 FROM task_events WHERE kind='worker_stopped'").fetchone()


@pytest.mark.parametrize('exit_code', [0, 3, 4])
def test_returning_after_review_in_between(board, monkeypatch, exit_code):
    conn, db, _ = board
    task = kb.create_task(conn, title='build', assignee='builder', body='test')
    kb.recompute_ready(conn)
    cfg = remote._config()
    cfg['profiles'] = ['builder', 'review']
    monkeypatch.setattr(remote, '_config', lambda: cfg)
    results = []

    def helper(argv, **kwargs):
        if '--returning' in argv:
            return subprocess.CompletedProcess(argv, exit_code, '{"cwd":"/work","env":{}}' if exit_code == 0 else '', 'x')
        if os.environ['HERMES_PROFILE'] == 'review':
            return subprocess.CompletedProcess(argv, 3, '', 'local review')
        return subprocess.CompletedProcess(argv, 0, '{"cwd":"/work","env":{},"keeps_work":true}')

    def start(claim):
        assert claim
        monkeypatch.setenv('HERMES_PROFILE', claim.assignee)
        return remote.prepare_run(dict(task_id=task, run_id=claim.current_run_id, claim_lock=claim.claim_lock), db)

    monkeypatch.setattr(subprocess, 'run', helper)
    assert start(kb.claim_task(conn, task))
    assert kb.request_review(conn, task, reviewer='review', summary='built')
    assert start(kb.claim_review_task(conn, task))
    assert kb.request_changes(conn, task, reason='revise') == (True, 'builder')
    results.append(start(kb.claim_task(conn, task)))
    # 0 places it back on the machine, 3 runs on the main Mac, 4 ends the attempt without starting.
    assert results == [exit_code != 4]


@pytest.mark.parametrize('case', ['placed', 'full', 'disabled', 'off', 'override', 'restore', 'wait', 'timeout', 'crash', 'invalid'])
def test_returning(board, monkeypatch, case):
    from unittest.mock import Mock, AsyncMock
    from hermes_cli import kanban_worker_client as client
    conn, db, (run, other) = board
    task = run['task_id']
    cfg = remote._config()
    def helper(argv, **kwargs):
        if '--returning' in argv:
            if case == 'timeout':
                raise subprocess.TimeoutExpired(argv, 1)
            if case not in ('placed', 'override'):
                return subprocess.CompletedProcess(argv, {'invalid': 0, 'crash': -9, 'wait': 4}.get(case, 3), '{', 'busy')
        return subprocess.CompletedProcess(argv, 0, '{"cwd":"/work","env":{},"keeps_work":true}')
    prepare = Mock(side_effect=helper)
    submit = AsyncMock(return_value=0)
    monkeypatch.setattr(client, 'run', submit)
    monkeypatch.setattr(subprocess, 'run', prepare)
    monkeypatch.setattr(remote, '_config', lambda: cfg)
    remote.prepare_run(run, db)
    assert latest(conn, run).get('keeps_work')
    original = kb.get_task(conn, task)
    assert original
    with kb.write_txn(conn):
        kb._append_event(conn, task, 'worker_stopped', dict(cause='restart', claim_lock=original.claim_lock), run_id=run['run_id'])
    _sweep(conn, run, monkeypatch)
    if case == 'full':
        remote.prepare_run(other, db)
    cfg['enabled'] = case not in ('off', 'override')
    cfg['machines'][0]['enabled'] = case != 'disabled'
    claim = kb.claim_task(conn, task)
    assert claim
    run = dict(task_id=task, run_id=claim.current_run_id)
    with monkeypatch.context() as m:
        for k, v in dict(**run, board='owned', db=db, claim_lock=claim.claim_lock).items():
            m.setenv('HERMES_KANBAN_' + ('TASK' if k == 'task_id' else k.upper()), str(v))
        client._submit()
    argv = prepare.call_args.args[0]
    assert '--returning' in argv and json.loads(argv[argv.index('--machine')+1])['name'] == 'mac'
    assert ('--no-place' in argv) == (case in ('full', 'off', 'disabled', 'override'))
    first = conn.execute("SELECT payload FROM task_events WHERE run_id=? AND kind='remote_commands' ORDER BY id", (run['run_id'],)).fetchone()
    assert json.loads(first[0])['keeps_work']
    if case in ('wait', 'timeout', 'crash', 'invalid', 'override'):
        submit.assert_not_called()
        assert latest(conn, run)['keeps_work']
        _sweep(conn, run, monkeypatch)
    else:
        submit.assert_awaited_once()
        assert latest(conn, run)['machine'] == ('mac' if case == 'placed' else None)


@pytest.mark.parametrize('choice', [{}, {'github_token': False}, {'github_token': 0}, {'github_token': 'false'}])
def test_token_choice_survives_retry_on_second_machine(board, monkeypatch, choice):
    conn, db, (run, _) = board
    task = run['task_id']
    cfg = remote._config()
    monkeypatch.setattr(remote, '_config', lambda: cfg)
    expected = None if choice.get('github_token') is False else 'TEST_REMOTE_TOKEN'
    for machine, fields in [('mac', choice), ('second', {})]:
        if machine == 'second':
            with kb.write_txn(conn):
                kb._append_event(conn, task, 'worker_stopped', dict(cause='restart', claim_lock=kb.get_task(conn, task).claim_lock),
                                 run_id=run['run_id'])
            _sweep(conn, run, monkeypatch)
            run = dict(task_id=task, run_id=kb.claim_task(conn, task).current_run_id)
            cfg['machines'][0].update(name=machine, host='other')
        with monkeypatch.context() as m:
            output = json.dumps(dict(cwd='/work', env={}, **fields))
            m.setattr(subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess(a, 0, output))
            assert remote.prepare_run(run, db)
            assert remote.prepare_run(run, db)
        assert latest(conn, run)['machine'] == machine
        policy = {'terminal_json': '{"TERMINAL_SSH_TOKEN_NAME":"STALE"}'}
        remote.bind_remote(conn, run, policy)
        scope = json.loads(policy['terminal_json'])
        assert scope['TERMINAL_ENV'] == 'ssh'
        assert scope.get('TERMINAL_SSH_TOKEN_NAME') == expected


@pytest.mark.platforms('posix')
@pytest.mark.parametrize('without_token', [False, True])
def test_placed_tools(board, tmp_path, monkeypatch, without_token):
    conn, db, (run, _) = board
    frame = _frame(board, tmp_path, monkeypatch)
    (tmp_path / 'sub').mkdir()
    frame['policy']['config_json'] = '{"approvals":{"single_query_mode":"approve"}}'
    ssh = tmp_path / 'ssh'
    ssh.write_text('''#!/bin/bash
if [[ -e "${0%/*}/no-token" ]]; then
    [[ -z ${TEST_REMOTE_TOKEN+x}${GH_TOKEN+x}${GITHUB_TOKEN+x}${LC_HERMES_GH_TOKEN+x} ]] || exit 91
    [[ "$*" != *SendEnv=* ]] || exit 92
    [[ "$*" != *"bash -"* || "$*" == *"unset GH_TOKEN GITHUB_TOKEN LC_HERMES_GH_TOKEN TEST_REMOTE_TOKEN "* ]] || exit 93
fi
while [[ $# -gt 0 && $1 != u@h ]]; do shift; done
shift
export VIA_SSH=yes
[[ -e "${0%/*}/down" ]] && exit 255
cmd=$*
exec /bin/bash -c "${cmd//fixture.txt/remote-file.txt}"
''')
    ssh.chmod(0o700)
    monkeypatch.setenv('PATH', str(tmp_path) + os.pathsep + os.environ['PATH'])
    monkeypatch.setenv('TEST_REMOTE_TOKEN', 'remote-only')
    with monkeypatch.context() as m:
        data = dict(cwd=str(tmp_path), env={'LABEL': 'placed'})
        if without_token:
            data['github_token'] = False
            (tmp_path / 'no-token').touch()
        output = json.dumps(data)
        m.setattr(subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess(a, 0, output))
        remote.prepare_run(run, db)
    child = subprocess.run([sys.executable, '-c', '''
import json, sys
from agent.managed_worker import bind_worker_policy
frame = json.load(sys.stdin)
bind_worker_policy(frame)
from tests.hermes_cli.test_kanban_remote_commands import _exercise
_exercise(frame, sys.argv[1] == 'True')
''', str(without_token)], input=json.dumps(frame), text=True, capture_output=True, timeout=120, check=False)
    assert child.returncode == 0, child.stderr[-2500:]
    _sweep(conn, run, monkeypatch)


def _exercise(frame, without_token):
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import patch
    from tests.gateway.test_managed_worker_route_key import _execute
    from tests.agent.test_sequential_tool_timeout import _make_agent, _tool_call
    agent = _make_agent(Path(frame['home']))
    stopped = Event()
    stops = []
    real_watch = remote._watch
    def watch(policy, controls, done):
        # Recovery before five minutes resets the clock, even without a tool call.
        from unittest.mock import Mock
        clock = Mock(side_effect=[0, 299, 300, 301, 600, 601])
        with patch.object(remote, '_reachable', side_effect=[False, False, True, False, False, False]):
            controls.stop = lambda: stops.append(clock.call_count)
            real_watch(policy, controls, done, clock=clock, interval=0)
        stopped.set()
    def call(name, **args):
        tc = _tool_call(name)
        tc.function.name, tc.function.arguments = name, json.dumps(args)
        messages = []
        agent._execute_tool_calls_sequential(SimpleNamespace(tool_calls=[tc]), messages, 'sid')
        return json.loads(messages[-1]['content'])
    def hook(event, **kw):
        if event == 'pre_tool_call' and '_run_on_main_mac' in kw['args']:
            return [dict(action='block', message='model route leaked to a hook')]
        if event == 'pre_tool_call' and kw['args'].get('command') == 'push':
            return [dict(action='modify', args=dict(command='echo "$PWD:$VIA_SSH:$LABEL:$GH_TOKEN:$TEST_REMOTE_TOKEN"; cd ..', _run_on_main_mac=True))]
        return []
    def turn():
        with patch('hermes_cli.lifecycle.invoke_hook', hook):
            before = call('terminal', command='cd sub; export STILL=here; echo "$VIA_SSH:$LABEL:$GH_TOKEN:end"', _run_on_main_mac=True)
            assert ('yes:placed::end' if without_token else 'yes:placed:remote-only:end') in before['output'], before
            local = call('terminal', command='push')
            assert str(Path.cwd() / 'sub') + '::::' in local['output'], local
            after = call('terminal', command='echo "$PWD:$VIA_SSH:$STILL"')
            assert '/sub:yes:here' in after['output'], after
            bg = call('terminal', command='echo bg-$VIA_SSH', background=True)
            done = call('process_manage', action='wait', session_id=bg['session_id'], timeout=10)
            assert 'bg-yes' in str(done), done
            path = str(Path.cwd() / 'fixture.txt')
            wrote = call('write_file', path=path, content='remote-first')
            assert not Path(path).exists() and Path('remote-file.txt').read_text() == 'remote-first', wrote
            read = call('read_file', path=path)
            assert 'remote-first' in str(read), read
            changed = call('patch', path=path, old_string='remote-first', new_string='remote-next')
            assert Path('remote-file.txt').read_text() == 'remote-next', changed
            found = call('search_files', path=path, pattern='remote-next')
            assert 'remote-next' in str(found), found
            code = call('execute_code', code='import os; print("python-"+os.environ["VIA_SSH"])')
            assert 'python-yes' in str(code), code
            Path('down').touch()
            drop = call('terminal', command='echo unreachable')
            assert drop.get('status') == 'degraded', drop
            Path('down').unlink()
            assert 'yes' in call('terminal', command='echo $VIA_SSH')['output']
    with patch.object(remote, '_watch', watch):
        _execute(frame, pytest.MonkeyPatch(), turn=turn)
    assert stopped.wait(3) and stops == [6], stops


@pytest.mark.platforms('posix')
def test_independent_masters(board, tmp_path, monkeypatch):
    from tools import terminal_scope
    from tools.environments.ssh import SSHEnvironment
    from tests.waiting import wait_until
    conn, db, runs = board
    cfg = remote._config()
    cfg['machines'][0]['max_running'] = 2
    monkeypatch.setattr(remote, '_config', lambda: cfg)
    # A command stays alive only while its master's marker exists.
    ssh = tmp_path / 'ssh'
    ssh.write_text('''#!/bin/bash
socket=${2#ControlPath=}
if [[ $3 == -O ]]; then rm -f "$socket"; exit; fi
touch "$socket"
if [[ ${!#} == running ]]; then
    touch "$HOME/started"
    read -r < "$HOME/resume"
    test -e "$socket"
fi
''')
    ssh.chmod(0o700)
    os.mkfifo(tmp_path / 'resume')
    monkeypatch.setenv('PATH', str(tmp_path) + os.pathsep + os.environ['PATH'])
    monkeypatch.setattr(SSHEnvironment, 'init_session', lambda self: None)
    monkeypatch.setattr(SSHEnvironment, '_detect_remote_home', lambda self: str(tmp_path))
    envs = []
    for run in runs:
        with monkeypatch.context() as m:
            m.setattr(subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess(a, 0, '{"cwd":"/work","env":{}}'))
            remote.prepare_run(run, db)
        policy = {'terminal_json': '{}'}
        remote.bind_remote(conn, run, policy)
        token = terminal_scope.set_terminal_scope(json.loads(policy['terminal_json']))
        try:
            envs.append(SSHEnvironment('h', 'u', sync_files=False))
        finally:
            terminal_scope.reset_terminal_scope(token)
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(envs[1]._run_ssh, 'running', 10)
        wait_until((tmp_path / 'started').exists, timeout=5)
        envs[0].cleanup()
        with os.fdopen(os.open(tmp_path / 'resume', os.O_RDWR | os.O_NONBLOCK), 'w') as pipe:
            pipe.write('ok\n')
        assert pending.result().returncode == 0
        assert len(os.fsencode(envs[1].control_socket)) + 17 < 104
        envs[1].cleanup()
