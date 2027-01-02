"""Whole-agent rules that need no second process: the switch, the ready helper, the slot count, the fence,
the tool lists, the guard seams and the secret strip."""
import json
import os
import stat
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from agent import desk_protocol as dp
from hermes_cli import kanban_remote_commands as remote
from hermes_cli import kanban_whole_agent as whole
from tests.agent import whole_agent_support as support


pytest_plugins = ['tests.agent.whole_agent_support']  # the `placed` fixture
pytestmark = pytest.mark.platforms('posix')


# ── tool lists ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize('name', ['terminal', 'process_manage', 'read_file', 'write_file', 'patch',
                                  'search_files', 'execute_code', 'vision_analyze'])
def test_remote_tools(name):
    assert dp.tool_route(name) == 'remote'


@pytest.mark.parametrize('name', ['kanban_show', 'kanban_complete', 'kanban_comment', 'action_item_add',
                                  'notify_jack', 'memory', 'session_search', 'skill_view', 'skills_list',
                                  'skill_manage'])
def test_desk_tools(name):
    assert dp.tool_route(name) == 'desk'


@pytest.mark.parametrize('name', ['delegate_task', 'browser_exec', 'browser_cdp', 'web_search', 'clarify',
                                  'cronjob', 'send_message', 'todo', 'anything_new', '', None])
def test_every_other_tool_is_refused_by_name(name):
    assert dp.tool_route(name) is None
    assert str(name) in dp.refusal(name)


# ── guard seams: the remote side with a fake peer ───────────────────────────

class FakePeer:
    """Stands in for the pipe to the desk: answers from ``replies`` and records every call."""

    def __init__(self, replies=None):
        self.replies, self.calls, self.lost = replies or {}, [], threading.Event()

    def call(self, op, **fields):
        self.calls.append((op, fields))
        reply = self.replies.get(op)
        if isinstance(reply, BaseException):
            raise reply
        return reply(fields) if callable(reply) else reply

    def send(self, frame):
        pass


@pytest.fixture
def seams(monkeypatch):
    """Install the remote's seams on the real modules for one test and put them back after."""
    from hermes_cli import middleware
    from hermes_cli import plugins
    import model_tools
    from tools import kanban_tools
    from agent import desk_remote, inline_tool_executors
    for module, names in ((plugins, ('_dispatch_pre_tool_call_hooks', 'invoke_hook', 'has_hook')),
                          (middleware, ('apply_tool_request_middleware', 'apply_llm_request_middleware')),
                          (kanban_tools, ('heartbeat_current_worker_from_env', 'inject_new_comments_from_env')),
                          (model_tools, ('handle_function_call',))):
        for name in names:
            monkeypatch.setattr(module, name, getattr(module, name))
    monkeypatch.setattr(inline_tool_executors, 'INLINE_TOOL_EXECUTORS', dict(inline_tool_executors.INLINE_TOOL_EXECUTORS))
    ran, seen = [], []

    def run_here(name, args, *a, **kw):
        ran.append(name)
        seen.append(args)
        return '"ran here"'
    monkeypatch.setattr(model_tools, 'handle_function_call', run_here)

    def install(peer):
        remote = desk_remote.Remote(peer)
        desk_remote._install_seams(remote)
        return remote, ran
    install.seen = seen  # type: ignore[attr-defined]
    return install


def allow(fields):
    return {'args': fields['args'], 'ticket': 'remote'}


@pytest.mark.parametrize('name', sorted(dp.REMOTE_TOOLS))
def test_remote_tool_runs_there_after_an_allowing_guard(seams, name):
    import model_tools
    peer = FakePeer({'guard': allow, 'request_mw': lambda f: {'payload': f['args'], 'original': f['args'],
                                                              'changed': False, 'trace': []}})
    _, ran = seams(peer)
    assert model_tools.handle_function_call(name, {'x': 1}) == '"ran here"'
    assert ran == [name] and [op for op, _ in peer.calls] == ['request_mw', 'guard']


@pytest.mark.parametrize('name', ['kanban_show', 'action_item_add', 'notify_jack', 'skill_view', 'skills_list',
                                  'skill_manage'])
def test_desk_tool_runs_at_the_desk(seams, name):
    import model_tools
    peer = FakePeer({'guard': lambda f: {'args': f['args'], 'ticket': 'ticket-1'},
                     'request_mw': lambda f: {'payload': f['args'], 'original': f['args'], 'changed': False,
                                              'trace': []}, 'tool': '"desk result"'})
    _, ran = seams(peer)
    assert model_tools.handle_function_call(name, {'x': 1}) == '"desk result"'
    assert ran == []
    tool = next(f for op, f in peer.calls if op == 'tool')
    assert tool['name'] == name and tool['ticket'] == 'ticket-1'


@pytest.mark.parametrize('name', ['delegate_task', 'browser_exec', 'web_search'])
def test_refused_tool_names_itself_and_never_reaches_a_hook_or_the_desk(seams, name):
    """Also the path ``execute_code`` takes: its nested calls enter ``handle_function_call`` directly."""
    import model_tools
    peer = FakePeer()
    _, ran = seams(peer)
    out = json.loads(model_tools.handle_function_call(name, {}))
    assert name in out['error'] and ran == [] and not [c for c in peer.calls if c[0] in ('tool', 'guard')]


@pytest.mark.parametrize('broken', [dp.DeskLinkLost('no answer to guard'), 'rubbish', {'args': {}},
                                    {'args': 'x', 'ticket': 'remote'}, {'args': {}, 'ticket': ''},
                                    {'args': {}, 'ticket': 'remote', 'extra': 1}, None])
def test_a_guard_that_cannot_answer_blocks_the_action(seams, broken):
    import model_tools
    peer = FakePeer({'guard': broken, 'request_mw': lambda f: {'payload': f['args'], 'original': f['args'],
                                                               'changed': False, 'trace': []}})
    _, ran = seams(peer)
    out = json.loads(model_tools.handle_function_call('terminal', {'command': 'rm -rf x'}))
    assert 'guard unavailable' in out['error'] and ran == []


def test_a_lost_link_after_an_allowing_guard_still_blocks(seams):
    import model_tools
    peer = FakePeer({'guard': lambda f: peer.lost.set() or {'args': f['args'], 'ticket': 'remote'},
                     'request_mw': lambda f: {'payload': f['args'], 'original': f['args'], 'changed': False,
                                              'trace': []}})
    _, ran = seams(peer)
    assert 'guard unavailable' in json.loads(model_tools.handle_function_call('terminal', {'command': 'x'}))['error']
    assert ran == []


def test_a_block_from_a_hook_is_returned_and_nothing_runs(seams):
    import model_tools
    peer = FakePeer({'guard': {'blocked': 'no pushing'}, 'request_mw': lambda f: {
        'payload': f['args'], 'original': f['args'], 'changed': False, 'trace': []}})
    _, ran = seams(peer)
    assert json.loads(model_tools.handle_function_call('terminal', {'command': 'git push'})) == {'error': 'no pushing'}
    assert ran == []


def test_a_modify_is_what_runs(seams):
    import model_tools
    peer = FakePeer({'guard': lambda f: {'args': {'command': 'echo safe'}, 'ticket': 'remote'},
                     'request_mw': lambda f: {'payload': f['args'], 'original': f['args'], 'changed': False,
                                              'trace': []}})
    _, ran = seams(peer)
    model_tools.handle_function_call('terminal', {'command': 'echo risky'})
    assert ran == ['terminal'] and seams.seen == [{'command': 'echo safe'}]


# ── the real pipe: a desk that is slow, sends rubbish or goes away ──────────

def pipe_pair(on_call, *, remote_call=None):
    """Two ``Peer`` ends over OS pipes in one process: ``remote`` asks, ``desk`` answers with *on_call*."""
    from agent.managed_worker import encode_frame
    r1, w1 = os.pipe()
    r2, w2 = os.pipe()
    # File objects, never raw fds: a write after close must fail here, not land in a reused descriptor.
    ends = (os.fdopen(w1, 'wb', buffering=0), os.fdopen(w2, 'wb', buffering=0))

    def writer(stream):
        return lambda frame: stream.write(encode_frame(frame))
    remote_end = dp.Peer(os.fdopen(r1, 'rb'), writer(ends[1]))
    desk_end = dp.Peer(os.fdopen(r2, 'rb'), writer(ends[0]), on_call=on_call)
    remote_end.start()
    desk_end.start()
    return remote_end, desk_end, ends


@pytest.mark.parametrize('at_desk', [False, True])
def test_slow_guard_answer_blocks(monkeypatch, at_desk):
    from agent import desk_remote
    monkeypatch.setattr(dp, 'GUARD_TIMEOUT_S', 0.5)
    release = threading.Event()
    remote_end, _, _ = pipe_pair(lambda frame: release.wait(5) and {'args': frame['args'], 'ticket': 'remote'})
    block, args = desk_remote.Remote(remote_end, at_desk).guard('terminal', {'command': 'x'})
    release.set()
    assert 'guard unavailable' in block and args is None


def test_desk_only_bridge_guard_and_ticket(monkeypatch):
    from types import SimpleNamespace
    from agent.desk_worker import Desk
    from hermes_cli import plugins
    import model_tools
    desk = Desk({}, SimpleNamespace(toolsets=['terminal']), None, None, commands_at_desk=True)
    seen = []

    def guard(name, args, **kw):
        seen.append(name)
        return ('not allowed' if name == 'process_manage' else None), None

    def call(target):
        args = {'calls': [{'name': target, 'arguments': {'action': 'list'}}]}
        grant = desk.op_guard(dict(name='tool_call', args=args, context={}))
        frame = dict(grant, name='tool_call')
        result = desk.op_tool(frame)
        with pytest.raises(ValueError, match='unknown ticket'):
            desk.op_tool(frame)
        return result

    monkeypatch.setattr(plugins, '_dispatch_pre_tool_call_hooks', guard)
    monkeypatch.setattr(model_tools, 'handle_function_call', lambda *a, **k: pytest.fail('blocked tool ran'))
    assert 'not allowed' in call('process_manage')
    assert seen == ['tool_call', 'process_manage'] and not desk.tickets
    for name in ('delegate_task', 'computer_use', 'unlisted'):
        result = call(name)
        assert name in result and '[main-mac-only]' in result
    assert desk.op_command_env({}) == {}


def test_rubbish_from_the_desk_blocks():
    from agent import desk_remote
    remote_end, _, _ = pipe_pair(lambda frame: 'not a guard answer')
    block, args = desk_remote.Remote(remote_end).guard('terminal', {'command': 'x'})
    assert 'guard unavailable' in block and args is None


def test_a_closed_pipe_blocks_and_fails_waiting_calls():
    from agent import desk_remote
    def disconnect(frame):
        w1.close()
        w2.close()
    remote_end, _, (w1, w2) = pipe_pair(disconnect)
    block, _ = desk_remote.Remote(remote_end).guard('terminal', {'command': 'x'})
    assert 'guard unavailable' in block and remote_end.lost.wait(5)
    with pytest.raises(dp.DeskLinkLost):
        remote_end.call('guard', name='terminal', args={})


# ── shell hooks: fail closed at the desk even when the config says otherwise ─

def spec(fail_closed):
    from agent.shell_hooks import ShellHookSpec
    return ShellHookSpec(event='pre_tool_call', command='guard.sh', matcher=None, timeout=5, fail_closed=fail_closed)


def outcome(**over):
    return {'error': None, 'timed_out': False, 'returncode': 0, 'stdout': '', 'stderr': '', 'elapsed_seconds': 0.1,
            **over}


@pytest.mark.parametrize('result', [outcome(error='spawn failed'), outcome(timed_out=True),
                                    outcome(returncode=1), outcome(stdout='Traceback (most recent call last)')])
def test_a_failing_shell_hook_blocks_at_the_desk_even_when_fail_open(monkeypatch, result):
    from agent import shell_hooks
    assert shell_hooks._evaluate_result(spec(False), result) is None  # today: fail open
    monkeypatch.setattr(shell_hooks, 'FORCE_FAIL_CLOSED', True)
    assert shell_hooks._evaluate_result(spec(False), result)['action'] == 'block'


def test_a_shell_hook_that_answers_keeps_its_meaning_at_the_desk(monkeypatch):
    from agent import shell_hooks
    monkeypatch.setattr(shell_hooks, 'FORCE_FAIL_CLOSED', True)
    modify = json.dumps({'action': 'modify', 'args': {'command': 'echo ok'}})
    assert shell_hooks._evaluate_result(spec(False), outcome(stdout=modify)) == {
        'action': 'modify', 'args': {'command': 'echo ok'}}
    assert shell_hooks._evaluate_result(spec(False), outcome()) is None


# ── secrets ─────────────────────────────────────────────────────────────────

def test_secrets_are_stripped_from_the_assignment():
    data = {'api_key': 'sk-abc', 'max_tokens': 4096, 'nested': {'password': 'x', 'keep': 'me', 'n': 3},
            'list': ['ghp_123', 'fine'], 'url': 'https://x', 'auth_token': '', 'Authorization': 'Bearer abc'}
    clean = dp.strip_secrets(data)
    assert clean == {'max_tokens': 4096, 'nested': {'keep': 'me', 'n': 3}, 'list': ['fine'], 'url': 'https://x',
                     'auth_token': ''}


def test_claude_token_becomes_the_claude_env_only(monkeypatch):
    from agent import desk_remote
    from agent import agent_runtime_helpers as helpers
    seen = []
    monkeypatch.setattr(helpers, '_provider_supplied_client', lambda agent, kwargs: seen.append(kwargs) or 'client')
    before = dict(os.environ)
    desk_remote._bind_claude('sk-MARKER-claude')
    agent = types.SimpleNamespace(provider='claude-subscription-directsdk-experimental')
    other = types.SimpleNamespace(provider='custom')
    assert helpers._provider_supplied_client(agent, {}) == 'client'
    assert helpers._provider_supplied_client(other, {}) == 'client'
    assert seen[0]['env']['CLAUDE_CODE_OAUTH_TOKEN'] == 'sk-MARKER-claude' and 'env' not in seen[1]
    assert dict(os.environ) == before


def test_the_token_setting_is_read_from_the_profile_only_for_claude(monkeypatch):
    from agent import desk_worker
    monkeypatch.setattr('hermes_cli.config.load_env', lambda: {dp.CLAUDE_TOKEN_SETTING: 'sk-x', 'OTHER': 'y'})
    claude = types.SimpleNamespace(provider='claude-subscription-directsdk-experimental')
    assert desk_worker.claude_token(claude) == {'CLAUDE_CODE_OAUTH_TOKEN': 'sk-x'}
    assert desk_worker.claude_token(types.SimpleNamespace(provider='custom')) == {}


def test_the_ssh_command_has_no_secret_and_gives_up_after_five_minutes():
    from agent import desk_worker
    cmd = desk_worker.ssh_command({'user': 'u', 'host': 'h', 'repo': '/r', 'home': '/h', 'python': '/p'}, {})
    assert 'ServerAliveInterval=30' in cmd and 'ServerAliveCountMax=10' in cmd
    assert dp.SILENCE_LIMIT_S > 300 and dp.FENCE_S > dp.SILENCE_LIMIT_S


# ── the switch, the ready helper, the count and the fence ───────────────────

def helper(tmp_path, body):
    path = tmp_path / 'agent-ready'
    path.write_text('#!/bin/bash\n' + body + '\n')
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


GOOD = """echo '{"ok": true, "python": "/p/python", "repo": "/r", "home": "/h"}'"""


def configure(monkeypatch, *, whole_agents=None, helper_path=None, max_running=2):
    machine = dict(name='mac', host='h', user='u', max_running=max_running)
    if whole_agents is not None:
        machine['whole_agents'] = whole_agents
    cfg = dict(enabled=True, profiles=['review'], prepare='helper', github_token_env='TEST_REMOTE_TOKEN',
               machines=[machine], **({'agent_ready': helper_path} if helper_path else {}))
    monkeypatch.setattr(remote, '_config', lambda: cfg)
    return cfg


def policy_of(placed):
    return types.SimpleNamespace(kanban_json=json.dumps(placed['context']))


def latest(placed, task=None):
    """The newest ``remote_commands`` event, read on a fresh connection (the plan wrote on its own)."""
    with whole.connect_closing(Path(placed['db'])) as conn:
        row = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='remote_commands' "
                           "ORDER BY id DESC LIMIT 1", (task or placed['task'],)).fetchone()
    return json.loads(row[0])


@pytest.mark.parametrize('switch', [None, {}, {'review': 0}, {'other': 1}, {'review': True}, {'review': -1}, 'yes'])
def test_switch_missing_or_zero_is_todays_way(placed, monkeypatch, tmp_path, switch):
    configure(monkeypatch, whole_agents=switch, helper_path=helper(tmp_path, GOOD))
    assert whole.whole_agent_plan(policy_of(placed)) is None
    assert 'agent' not in latest(placed) and 'agent_reason' not in latest(placed)


@pytest.mark.parametrize('body, reason', [(None, 'no agent_ready helper'), ('exit 3', 'agent_ready refused (3)'),
                                          ('echo nonsense', 'agent_ready gave no go'),
                                          ('echo \'{"ok": false}\'', 'agent_ready gave no go'),
                                          ('echo \'{"ok": true, "python": "rel", "repo": "/r", "home": "/h"}\'',
                                           'agent_ready gave no go'),
                                          ('sleep 30', 'agent_ready timed out')])
def test_helper_missing_refusing_or_hanging_is_todays_way(placed, monkeypatch, tmp_path, body, reason):
    monkeypatch.setattr(whole, 'CHECK_TIMEOUT_S', 1)
    configure(monkeypatch, whole_agents={'review': 1}, helper_path=None if body is None else helper(tmp_path, body))
    started = time.monotonic()
    assert whole.whole_agent_plan(policy_of(placed)) is None
    assert latest(placed)['agent_reason'] == reason and 'agent' not in latest(placed)
    assert time.monotonic() - started < 10


def test_a_missing_helper_file_is_todays_way(placed, monkeypatch, tmp_path):
    configure(monkeypatch, whole_agents={'review': 1}, helper_path=str(tmp_path / 'nope'))
    assert whole.whole_agent_plan(policy_of(placed)) is None
    assert latest(placed)['agent_reason'] == 'agent_ready could not run'


def test_helper_is_asked_with_the_machine_and_profile(placed, monkeypatch, tmp_path):
    log = tmp_path / 'args'
    configure(monkeypatch, whole_agents={'review': 1}, helper_path=helper(tmp_path, f'echo "$@" > {log}\n{GOOD}'))
    assert whole.whole_agent_plan(policy_of(placed)) is not None
    assert log.read_text().strip() == 'check --machine mac --profile review'


def test_go_records_the_agent_on_the_remote_commands_event(placed, monkeypatch, tmp_path):
    configure(monkeypatch, whole_agents={'review': 1}, helper_path=helper(tmp_path, GOOD))
    plan = whole.whole_agent_plan(policy_of(placed))
    assert plan['python'] == '/p/python' and plan['machine'] == 'mac' and plan['cwd'] == str(placed['there'])
    assert latest(placed)['agent'] == 'there' and latest(placed)['machine'] == 'mac'
    assert whole.whole_agent_plan(policy_of(placed)) is None  # a retry of the same start decides once


def test_only_as_many_whole_agents_as_the_switch_says(placed, monkeypatch, tmp_path):
    configure(monkeypatch, whole_agents={'review': 1}, helper_path=helper(tmp_path, GOOD))
    assert whole.whole_agent_plan(policy_of(placed)) is not None
    task, run, _ = support.place_card(placed['conn'], placed['db'], placed['tmp'], placed['there'],
                                            monkeypatch, 'second', config=remote._config())
    second = dict(placed['context'], task_id=task, run_id=run)
    assert whole.whole_agent_plan(types.SimpleNamespace(kanban_json=json.dumps(second))) is None
    assert latest(placed, task)['agent_reason'] == 'whole agents full'


def test_two_cards_starting_together_cannot_both_take_the_last_slot(placed, monkeypatch, tmp_path):
    configure(monkeypatch, whole_agents={'review': 1}, helper_path=helper(tmp_path, GOOD))
    cards = [dict(placed['context'])]
    task, run, _ = support.place_card(placed['conn'], placed['db'], placed['tmp'], placed['there'], monkeypatch,
                                      'second', config=remote._config())
    cards.append(dict(placed['context'], task_id=task, run_id=run))
    plans, barrier = [], threading.Barrier(2)

    def start(context):
        barrier.wait()
        plans.append(whole.whole_agent_plan(types.SimpleNamespace(kanban_json=json.dumps(context))))
    threads = [threading.Thread(target=start, args=(c,)) for c in cards]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert len([p for p in plans if p]) == 1, plans


def test_unreadable_config_is_todays_way(placed, monkeypatch):
    monkeypatch.setattr(remote, '_config', lambda: (_ for _ in ()).throw(RuntimeError('broken')))
    assert whole.whole_agent_plan(policy_of(placed)) is None


def test_a_card_that_is_not_placed_is_never_a_whole_agent(placed, monkeypatch, tmp_path):
    configure(monkeypatch, whole_agents={'review': 1}, helper_path=helper(tmp_path, GOOD))
    with remote.connect_closing(board='owned') as conn:
        task = support.kb.create_task(conn, title='plain', assignee='review', body='x')
        support.kb.recompute_ready(conn)
        run = support.kb.claim_task(conn, task).current_run_id
    plain = dict(placed['context'], task_id=task, run_id=run)
    assert whole.whole_agent_plan(types.SimpleNamespace(kanban_json=json.dumps(plain))) is None


def test_the_fence_holds_a_card_until_the_old_worker_is_gone_or_seven_minutes_passed(tmp_path, monkeypatch):
    monkeypatch.setattr(whole, 'get_default_hermes_root', lambda: tmp_path)
    assert whole.fence_reason('t1') is None
    whole.write_fence('t1', 1, 'mac')
    assert 'not confirmed gone' in whole.fence_reason('t1')
    whole.write_fence('t1', 1, 'mac', gone=True)
    assert whole.fence_reason('t1') is None
    path = whole.fence_path('t1')
    fresh = json.loads(path.read_text())
    path.write_text(json.dumps(dict(fresh, gone=False, last_sign=time.time() - dp.FENCE_S + 5)))
    assert whole.fence_reason('t1') is not None
    path.write_text(json.dumps(dict(fresh, gone=False, last_sign=time.time() - dp.FENCE_S - 1)))
    assert whole.fence_reason('t1') is None
    path.write_text('{broken')
    assert whole.fence_reason('t1') == 'cannot read the remote agent fence'
    assert dp.FENCE_S == 420  # seven minutes, as decided


def test_a_fenced_card_does_not_start_before_the_fence_ends(placed, monkeypatch, tmp_path):
    import asyncio
    monkeypatch.setattr(whole, 'get_default_hermes_root', lambda: tmp_path)
    monkeypatch.setattr(whole, 'FENCE_S', 1)
    whole.write_fence(placed['task'], placed['run'], 'mac')
    argv = ['python', '-m', 'agent.managed_worker']
    started = time.monotonic()
    assert asyncio.run(whole.worker_argv(policy_of(placed), argv)) == argv  # switch off: today's worker, after the wait
    assert time.monotonic() - started >= 1


def test_the_remote_group_ends_clean_and_reports_it():
    """``end_group_cleanly`` kills the other members of its group and exits 0 only when none is left."""
    code = ("import os, subprocess, sys\n"
            "os.setsid()\n"
            "subprocess.Popen(['sleep', '60'])\n"
            "from agent.desk_remote import end_group_cleanly\n"
            "end_group_cleanly()\n")
    done = subprocess.run([sys.executable, '-c', code], cwd=support.REPO, timeout=60, check=False,
                          env={**os.environ, 'PYTHONPATH': str(support.REPO)})
    assert done.returncode == 0
