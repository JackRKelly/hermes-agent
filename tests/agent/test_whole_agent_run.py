"""A whole-agent card end to end: the desk here, the model loop in a process started through a fake SSH."""
import json
import subprocess


import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_remote_commands as remote
from tests.agent import whole_agent_support as support

pytestmark = pytest.mark.platforms('posix')


@pytest.fixture
def placed(tmp_path, monkeypatch):
    """A claimed card on a throwaway board, already placed on 'the other machine' (a folder)."""
    from tests.gateway.test_managed_turn_contract import assignment
    for name in ('HERMES_KANBAN_DB', 'HERMES_KANBAN_BOARD', 'HERMES_DELEGATED_CHILD'):
        monkeypatch.delenv(name, raising=False)
    for name in ('HERMES_KANBAN_HOME', 'HERMES_HOME', 'HOME'):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv('HERMES_PROFILE', 'review')
    monkeypatch.setattr(remote, 'get_default_hermes_root', lambda: tmp_path)
    support.install_fake_ssh(tmp_path, monkeypatch)
    there, work, home = tmp_path / 'there', tmp_path / 'work', tmp_path / 'remote-home'
    for folder in (there, work, home):
        folder.mkdir()
    model = support.start_model([])
    kb.create_board('owned')
    with remote.connect_closing(board='owned') as conn:
        db = conn.execute('PRAGMA database_list').fetchone()[2]
        task = kb.create_task(conn, title='placed card', assignee='review', body='do the work')
        kb.recompute_ready(conn)
        run = kb.claim_task(conn, task).current_run_id
        claimed = kb.get_task(conn, task)
        cfg = dict(enabled=True, profiles=['review'], prepare='helper', github_token_env='TEST_REMOTE_TOKEN',
                   machines=[dict(name='mac', host='h', user='u', max_running=1)])
        with monkeypatch.context() as m:
            m.setattr(subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess(
                a, 0, json.dumps(dict(cwd=str(there), env={'LABEL': 'placed'}))))
            m.setattr(remote, '_config', lambda: cfg)
            remote.prepare_run(dict(task_id=task, run_id=run), db)
        frame, _ = assignment(tmp_path, monkeypatch)
        context = dict(task_id=task, run_id=run, db=db, board='owned', profile='review', workspace=str(work),
                       workspaces_root=str(tmp_path), claim_lock=claimed.claim_lock, branch=None, tenant=None,
                       goal_mode=False, max_runtime_seconds=None, skills=[], context='test')
        config = {'model': {'provider': 'custom', 'base_url': f'http://127.0.0.1:{model.server_port}/v1',
                            'default': 'fixture'}, 'providers': {}, 'fallback_providers': [],
                  'approvals': {'mode': 'off'}}
        request = json.loads(frame['policy']['request_json'])
        request['base_url'] = config['model']['base_url']
        frame['policy'].update(source='kanban', platform='cli', ignore_user_config=False, cwd=str(work),
                               config_json=json.dumps(config), request_json=json.dumps(request),
                               kanban_json=json.dumps(context),
                               toolsets=['terminal', 'file', 'code_execution', 'kanban', 'memory', 'skills',
                                         'session_search', 'delegation', 'browser'])
        frame.update(ignore_user_config=False, home=str(tmp_path))
        frame['scope']['profile_id'] = str(tmp_path)
        plan = dict(machine='mac', host='h', user='u', cwd=str(there), env={'LABEL': 'placed'},
                    python=support.sys.executable, repo=str(support.REPO), home=str(home))
        from hermes_state import SessionDB
        SessionDB().create_session('sid', source='kanban')
        yield dict(conn=conn, db=db, task=task, run=run, frame=frame, plan=plan, model=model, there=there,
                   work=work, tmp=tmp_path, home=home)
    model.shutdown()


def board_kinds(placed):
    rows = placed['conn'].execute('SELECT kind FROM task_events WHERE task_id=? ORDER BY id', (placed['task'],))
    return [r[0] for r in rows]


def test_full_run(placed):
    steps = [{'calls': [('kanban_show', {})]},
             {'calls': [('terminal', {'command': 'echo from-there > ran.txt && pwd'})]},
             {'calls': [('write_file', {'path': str(placed['there'] / 'out.txt'), 'content': 'written'})]},
             {'calls': [('kanban_comment', {'task_id': placed['task'], 'body': 'halfway'})]},
             {'calls': [('kanban_complete', {'summary': 'all done'})]},
             {'say': 'finished'}]
    for step in steps:
        placed['model'].script.put(step)
    desk = support.Desk(placed['frame'], placed['plan'])
    result = desk.wait('result', timeout=180)
    desk.finish()
    assert desk.process.returncode == 0, desk.tail()[-500:]

    assert result['result']['final_response'] == 'finished', (result, desk.tail())
    assert not list(placed['home'].rglob('*.db'))
    assert (placed['there'] / 'ran.txt').read_text().strip() == 'from-there'
    assert (placed['there'] / 'out.txt').read_text() == 'written'
    task = kb.get_task(placed['conn'], placed['task'])
    assert task.status == 'done'
    kinds = board_kinds(placed)
    assert 'worker_bound' in kinds and 'commented' in kinds and 'completed' in kinds, kinds
    from hermes_state import SessionDB
    roles = [m['role'] for m in SessionDB().get_messages('sid')]
    assert roles.count('tool') == 5 and roles[0] == 'user', roles
