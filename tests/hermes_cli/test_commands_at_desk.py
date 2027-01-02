"""Scratch cards share the machine's slots, never its workspace."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb, kanban_remote_commands as remote, kanban_whole_agent as whole
from tests.hermes_cli.test_kanban_urgent_lane import _card, _tick

pytest_plugins = ['tests.hermes_cli.test_kanban_urgent_lane']


@pytest.fixture
def fleet(kanban_home, monkeypatch):
    machine = dict(name='mac', host='host', user='user', max_running=2, whole_agents={'engineering': 1})
    cfg = dict(enabled=True, profiles=['builder'], prepare='helper', github_token_env='TEST_REMOTE_TOKEN',
               commands_at_desk=['engineering'], machines=[machine], max_total=4, agent_ready='check')
    monkeypatch.setattr(remote, '_config', lambda: cfg)
    monkeypatch.setenv('HERMES_PROFILE', 'engineering')
    monkeypatch.setattr(remote, '_prepare', lambda *a: pytest.fail('must not prepare'))
    monkeypatch.setattr(whole, '_ready', lambda *a: (dict(home='/home', repo='/repo', python='/python'), None))
    with remote.connect_closing() as conn:
        yield conn, cfg, machine


def start(conn, task):
    card = kb.get_task(conn, task)
    params = dict(task_id=task, run_id=card.current_run_id, claim_lock=card.claim_lock, profile='engineering',
                  db=conn.execute('PRAGMA database_list').fetchone()[2])
    assert remote.prepare_run(params, params['db'])
    policy = SimpleNamespace(kanban_json=json.dumps(params))
    return asyncio.run(whole.worker_argv(policy, ['local']))


@pytest.mark.parametrize('case', ['default', 'list', 'machine', 'invalid', 'boolean', 'pinned', 'paused', 'down', 'full'])
def test_local_limit(fleet, monkeypatch, spawn_fn, spawns, case):
    conn, cfg, machine = fleet
    if case in ('default', 'machine'):
        del cfg['commands_at_desk']
    if case in ('default', 'list'):
        del machine['whole_agents']
    if case == 'invalid':
        cfg['commands_at_desk'] = ['engineering', 1]
    if case == 'boolean':
        machine['whole_agents']['engineering'] = True
    if case == 'paused':
        machine['enabled'] = False
    if case == 'full':
        machine['max_running'] = 0
    if case == 'down':
        monkeypatch.setattr(whole, '_ready', lambda *a: (None, 'not ready'))
    first = _card(conn, '[main-mac-only]' if case == 'pinned' else 'first', priority=2)
    _card(conn, 'second' if case != 'pinned' else '[main-mac-only]')
    _tick(conn, spawn_fn, max_in_progress=1)
    assert start(conn, first) == ['local']
    assert spawns == [first]
    assert remote.remote_places(conn).main == 1


@pytest.mark.parametrize('total', [4, None])
def test_no_checkout_and_no_local_overflow(fleet, spawn_fn, spawns, total):
    conn, cfg, _ = fleet
    if not total:
        del cfg['max_total']
    cfg['profiles'].append('engineering')  # desk takes precedence over the old switch
    local = _card(conn, '[main-mac-only]', priority=3)
    first = _card(conn, 'there', priority=2)
    _card(conn, 'waiting')
    _tick(conn, spawn_fn, max_in_progress=1)
    assert start(conn, local) == ['local']
    assert spawns == [local, first]
    argv = start(conn, first)
    assert 'agent.desk_worker' in argv
    plan = json.loads(argv[-1])
    assert plan['commands_at_desk'] and plan['cwd'] == '/repo'
    places = remote.remote_places(conn)
    assert places.main == 1 and places.used['mac'] == 1
    _tick(conn, spawn_fn, max_in_progress=1)
    assert spawns == [local, first]
