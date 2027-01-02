"""A whole-agent card end to end: the desk here, the model loop in a process started through a fake SSH."""
import json
import os
import signal
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_whole_agent import fence_reason
from tests.agent import whole_agent_support as support

from tests.waiting import wait_until

pytest_plugins = ['tests.agent.whole_agent_support']  # the `placed` fixture
pytestmark = pytest.mark.platforms('posix')

MARKER = 'sk-MARKER-whole-agent-secret-0123456789'


def board_kinds(placed):
    rows = placed['conn'].execute('SELECT kind FROM task_events WHERE task_id=? ORDER BY id', (placed['task'],))
    return [r[0] for r in rows]


def roles(placed):
    from hermes_state import SessionDB
    return [m['role'] for m in SessionDB(placed['tmp'] / 'state.db').get_messages('sid')]


def script(placed, steps):
    for step in steps:
        placed['model'].script.put(step)


def first_request(placed, timeout=60):
    wait_until(lambda: placed['model'].requests, timeout=timeout, what='first model request')


def test_full_run(placed):
    script(placed, [{'calls': [('kanban_show', {})]},
                    {'calls': [('terminal', {'command': 'echo from-there > ran.txt && pwd'})]},
                    {'calls': [('write_file', {'path': str(placed['there'] / 'out.txt'), 'content': 'written'})]},
                    {'calls': [('kanban_comment', {'task_id': placed['task'], 'body': 'halfway'})]},
                    {'calls': [('kanban_complete', {'summary': 'all done'})]},
                    {'say': 'finished'}])
    desk = support.Desk(placed['frame'], placed['plan'])
    result = desk.wait('result', timeout=180)
    desk.finish()
    assert desk.process.returncode == 0, desk.tail()[-500:]

    assert result['result']['final_response'] == 'finished', (result, desk.tail())
    assert not list(placed['home'].rglob('*.db'))  # the other machine never opened a database
    assert (placed['there'] / 'ran.txt').read_text().strip() == 'from-there'
    assert (placed['there'] / 'out.txt').read_text() == 'written'
    assert kb.get_task(placed['conn'], placed['task']).status == 'done'
    kinds = board_kinds(placed)
    assert {'worker_bound', 'commented', 'completed'} <= set(kinds), kinds
    assert roles(placed) == ['user'] + ['assistant', 'tool'] * 5 + ['assistant']
    # A clean close confirms the remote group is gone, so the card may start again at once.
    assert fence_reason(placed['task']) is None


def test_scratch_engineering(placed, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from hermes_cli import kanban_remote_commands as remote, kanban_whole_agent as whole
    conn, work = placed['conn'], placed['work']
    task = kb.create_task(conn, title='scratch', assignee='engineering')
    card = kb.claim_task(conn, task)
    context = dict(placed['context'], task_id=task, profile='engineering', run_id=card.current_run_id,
                   claim_lock=card.claim_lock)
    frame = placed['frame']
    frame['policy']['kanban_json'] = json.dumps(context)
    terminal = json.loads(frame['policy']['terminal_json'])
    terminal.update(TERMINAL_ENV='local', TERMINAL_CWD=str(work))
    frame['policy']['terminal_json'] = json.dumps(terminal)
    monkeypatch.setenv('HERMES_PROFILE', 'engineering')
    machine = dict(name='mac', host='h', user='u', max_running=2, whole_agents={'engineering': 1})
    cfg = dict(enabled=True, commands_at_desk=['engineering'], machines=[machine], agent_ready='check')
    monkeypatch.setattr(remote, '_config', lambda: cfg)
    ready = {k: placed['plan'][k] for k in ('python', 'repo', 'home')}
    monkeypatch.setattr(whole, '_ready', lambda *a: (ready, None))
    assert remote.prepare_run(context, context['db'])
    argv = asyncio.run(whole.worker_argv(SimpleNamespace(**frame['policy']), ['local']))
    assert 'agent.desk_worker' in argv
    script(placed, [{'calls': [('delegate_task', {})]},
                    {'calls': [('terminal', {'command': 'touch blocked.txt'})]},
                    {'calls': [('terminal', {'command': 'pwd > ran.txt'})]},
                    {'calls': [('write_file', {'path': 'out.txt', 'content': 'written'})]},
                    {'calls': [('kanban_comment', {'task_id': task, 'body': 'halfway'})]},
                    {'calls': [('kanban_complete', {'summary': 'all done'})]}, {'say': 'finished'}])
    rules = [{'tool': 'terminal', 'contains': 'touch blocked.txt', 'do': 'block'}]
    desk = support.Desk(frame, json.loads(argv[-1]), hook_rules=rules)
    desk.wait('result', timeout=180)
    desk.finish()
    assert desk.process.returncode == 0, desk.tail()
    assert '[main-mac-only]' in json.dumps(placed['model'].requests), desk.tail()
    assert not (work / 'blocked.txt').exists() and 'blocked by the test guard' in json.dumps(placed['model'].requests)
    assert work.samefile((work / 'ran.txt').read_text().strip()), desk.tail()
    assert (work / 'out.txt').read_text() == 'written'
    assert 'desk ran write_file' in desk.tail() and 'desk ran terminal' in desk.tail()
    assert 'commented' in board_kinds(dict(placed, task=task)) and kb.get_task(conn, task).status == 'done'
    assert not list(placed['home'].rglob('*.db'))


def test_guards_block_modify_and_main_mac_route(placed):
    """A refused command never runs; a modify is applied; a hook's main-Mac route runs at the desk."""
    terminal = json.loads(placed['frame']['policy']['terminal_json'])
    terminal.update(TERMINAL_SSH_RUN='t:r', TERMINAL_SSH_HOST='h', TERMINAL_SSH_USER='u')  # a placed card's scope
    placed['frame']['policy']['terminal_json'] = json.dumps(terminal)
    main = placed['work'] / 'main.txt'
    rules = [{'tool': 'terminal', 'contains': 'touch blocked.txt', 'do': 'block'},
             {'tool': 'terminal', 'contains': 'echo orig', 'do': 'modify', 'args': {'command': 'echo modified > mod.txt'}},
             {'tool': 'terminal', 'contains': 'echo gh', 'do': 'modify',
              'args': {'command': f'echo main > {main}', '_run_on_main_mac': True}}]
    script(placed, [{'calls': [('terminal', {'command': 'touch blocked.txt'})]},
                    {'calls': [('terminal', {'command': 'echo orig'})]},
                    {'calls': [('terminal', {'command': 'echo gh'})]},
                    {'say': 'ok'}])
    desk = support.Desk(placed['frame'], placed['plan'], hook_rules=rules)
    desk.wait('result', timeout=180)
    desk.finish()
    assert not (placed['there'] / 'blocked.txt').exists() and not (placed['work'] / 'blocked.txt').exists()
    assert (placed['there'] / 'mod.txt').read_text().strip() == 'modified'
    assert main.read_text().strip() == 'main'
    assert not (placed['there'] / 'main.txt').exists()
    assert desk.errors.count('INFO:agent.desk_worker:desk ran terminal\n') == 1, desk.tail()
    from hermes_state import SessionDB
    assert 'blocked by the test guard' in json.dumps([m['content'] for m in SessionDB(placed['tmp'] / 'state.db').get_messages('sid')])


def test_comment_during_the_run_reaches_the_agent(placed):
    script(placed, [{'calls': [('terminal', {'command': 'sleep 14'})]}, {'say': 'noted'}])
    desk = support.Desk(placed['frame'], placed['plan'])
    first_request(placed)
    with support.remote.connect_closing(board='owned') as conn:
        kb.add_comment(conn, placed['task'], 'human', 'please also check the widget')
    desk.wait('result', timeout=180)
    desk.finish()
    assert 'please also check the widget' in json.dumps(placed['model'].requests[-1]), desk.tail()


def test_stop_ends_the_run(placed):
    script(placed, [{'calls': [('terminal', {'command': 'touch started && sleep 120'})]}, {'say': 'never'}])
    desk = support.Desk(placed['frame'], placed['plan'])
    first_request(placed)
    remote = desk.remote_pids()[0]
    wait_until((placed['there'] / 'started').exists, timeout=30)
    desk.stop()
    result = desk.wait('result', timeout=60)
    desk.finish()
    assert result['result'].get('interrupted'), result
    assert support.pids_gone([remote])


@pytest.mark.parametrize('at_desk', [False, True])
def test_desk_killed_ends_the_remote(placed, at_desk):
    placed['plan']['commands_at_desk'] = at_desk
    script(placed, [{'calls': [('terminal', {'command': 'sleep 120'})]}, {'say': 'never'}])
    desk = support.Desk(placed['frame'], placed['plan'])
    first_request(placed)
    remote = desk.remote_pids()[0]
    started = time.monotonic()
    desk.process.kill()
    assert support.pids_gone([remote], timeout=30)
    assert time.monotonic() - started < 30
    assert fence_reason(placed['task']) is not None  # nobody confirmed it: the card waits out the fence


@pytest.mark.parametrize('at_desk', [False, True])
def test_frozen_link_ends_the_remote_after_its_limit(placed, at_desk):
    placed['plan']['commands_at_desk'] = at_desk
    script(placed, [{'calls': [('terminal', {'command': 'sleep 120'})]}, {'say': 'never'}])
    desk = support.Desk(placed['frame'], placed['plan'], protocol={'SILENCE_LIMIT_S': 5, 'PING_S': 1})
    first_request(placed)
    remote = desk.remote_pids()[0]
    os.kill(desk.process.pid, signal.SIGSTOP)
    try:
        assert support.pids_gone([remote], timeout=40)
    finally:
        os.kill(desk.process.pid, signal.SIGCONT)
        desk.process.kill()
    assert fence_reason(placed['task']) is not None


def test_secrets_only_in_the_pipe(placed):
    """The token reaches the remote process through the pipe and nowhere else."""
    config = json.loads(placed['frame']['policy']['config_json'])
    config['providers'] = {'x': {'api_key': MARKER + '-config'}}
    placed['frame']['policy']['config_json'] = json.dumps(config)
    script(placed, [{'calls': [('terminal', {'command': 'env; ls -la /proc/self/environ 2>/dev/null; true'})]},
                    {'say': 'ok'}])
    desk = support.Desk(placed['frame'], placed['plan'], claude_marker=MARKER)
    desk.wait('result', timeout=180)
    desk.finish()
    hits = []
    for path in placed['tmp'].rglob('*'):
        if path.is_file():
            try:
                if MARKER.encode() in path.read_bytes():
                    hits.append(str(path))
            except OSError:
                pass
    assert not hits, hits
    assert MARKER not in desk.tail(10 ** 6)
    assert MARKER not in json.dumps(placed['model'].requests)
    dump = ' '.join(str(tuple(r)) for r in placed['conn'].execute('SELECT * FROM task_events'))
    assert MARKER not in dump
    assert 'CLAUDE_CODE_OAUTH_TOKEN' not in json.dumps(placed['model'].requests)


def test_execute_code_calls_follow_the_same_rules(placed):
    code = ("from hermes_tools import terminal\n"
            "print(terminal('echo code-ran > code.txt && pwd'))\n")
    script(placed, [{'calls': [('execute_code', {'code': code})]}, {'say': 'ok'}])
    desk = support.Desk(placed['frame'], placed['plan'])
    desk.wait('result', timeout=180)
    desk.finish()
    assert (placed['there'] / 'code.txt').read_text().strip() == 'code-ran'
