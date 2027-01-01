"""Exercise the real dispatch gate without executing a shell or contacting a provider."""
import json
import shlex
from types import SimpleNamespace

import pytest

from agent.turn_tool_round import run_tool_round
from hermes_cli.kanban_reply_lane import limit_draft
from run_agent import AIAgent


@pytest.mark.parametrize('name,args', [
    ('patch', {}), ('execute_code', {}), ('delegate_task', {}), ('kanban_create', {}),
    ('terminal', {'command': 'git push'}), ('terminal', {'command': 'gh pr merge 1'}),
    ('write_file', {'path': '../repo/a.txt', 'content': 'x'}), ('action_item_add', {'kind': 'pr_merge'}),
])
def test_draft_round_refuses_non_draft(tmp_path, name, args):
    agent = AIAgent.__new__(AIAgent)
    agent.provider, agent.model, agent.session_id = 'nous', 'm', 'draft'
    agent._base_url, agent.api_mode = '', 'chat_completions'
    agent.max_iterations, agent.iteration_budget = 16, SimpleNamespace(max_total=16)
    agent.valid_tool_names = {name, 'action_item_add', 'terminal', 'write_file'}
    agent.tools = [{'function': {'name': tool}} for tool in agent.valid_tool_names]
    agent.quiet_mode, agent.verbose_logging, agent.log_prefix = True, False, ''
    agent._invalid_tool_retries = agent._invalid_json_retries = 0
    agent._buffer_vprint = lambda *a, **kw: None
    agent._execute_tool_calls = lambda *a, **kw: pytest.fail('unexpected tool execution')
    limit_draft(agent, tmp_path)
    assert agent.valid_tool_names == {'action_item_add', 'terminal', 'write_file'}
    call = SimpleNamespace(id='call_a', type='function', function=SimpleNamespace(name=name, arguments=json.dumps(args)))
    messages = []
    result = run_tool_round(
        agent, assistant_message=SimpleNamespace(content='', tool_calls=[call]), finish_reason='tool_calls',
        messages=messages, conversation_history=[], api_call_count=1, effective_task_id='t', user_message='draft',
        system_message='', active_system_prompt='', compression_attempts=0, max_compression_attempts=1,
        final_response=None, failed=False, _turn_exit_reason=None, truncated_tool_call_retries=0, current_turn_user_idx=0)
    assert result.action == 'continue'
    assert messages[-1]['role'] == 'tool' and messages[-1]['tool_call_id'] == 'call_a'


def test_helper_rewrites_are_idempotent(tmp_path, monkeypatch):
    from hermes_cli import kanban_reply_tools as tools
    monkeypatch.setattr(tools, 'get_default_hermes_root', lambda **kw: tmp_path)
    source = 'email:work:abc:123'
    draft = 'reply_email.py draft --body-file body.txt'
    for key, command in [
        (source, 'email_monitor.py show --account work --message 123 --thread'),
        (source, 'action_item.py emit-email --body-file body.txt --tool-args'),
        ('msg:slack:T:D:1', 'message_monitor.py show --source-key slack:T:D --last-messages-file msgs.json'),
        ('msg:slack:T:D:1', 'action_item.py emit-message --draft-file body.txt --tool-args'),
        (source, draft),
    ]:
        rebuilt = tools._command(tmp_path, f'python3 {tmp_path}/scripts/{command}', key)
        assert tools._command(tmp_path, rebuilt, key) == rebuilt
    for suffix in ['--source email:work:abc:124', f'--source {source} --thread', f'--sour {source}']:
        with pytest.raises(ValueError):
            tools._command(tmp_path, f'python3 {tmp_path}/scripts/{draft} {suffix}', source)


@pytest.mark.parametrize('leading', [None, 'email:work:abc:123', 'email:work:abc:12f'])
def test_email_draft_preserves_source_on_replay(tmp_path, monkeypatch, leading):
    from hermes_cli import kanban_reply_tools as tools
    monkeypatch.setattr(tools, 'get_default_hermes_root', lambda **kw: tmp_path)
    source = 'email:work:abc:123'
    script = tmp_path / 'scripts' / 'reply_email.py'
    prefix = ['--source', leading] if leading else []
    command = shlex.join(['python3', str(script), *prefix, 'draft', '--body-file', 'body.txt'])
    rebuilt = tools._command(tmp_path, command, source)
    draft = ['draft', '--body-file', str(tmp_path / 'body.txt')]
    assert shlex.split(rebuilt)[2:] == (prefix + draft if leading else draft + ['--source', source])
    assert tools._command(tmp_path, rebuilt, source) == rebuilt

    guard = tools.draft_guard(tmp_path, source)
    call = SimpleNamespace(name='terminal', arguments={'command': command, 'workdir': '..'})
    for _ in range(2):
        assert guard(call)
        assert json.loads(call.arguments) == {'command': rebuilt, 'workdir': str(tmp_path.resolve())}


def test_email_redraft_refuses_other_sources_and_forms(tmp_path, monkeypatch):
    from hermes_cli import kanban_reply_tools as tools
    monkeypatch.setattr(tools, 'get_default_hermes_root', lambda **kw: tmp_path)
    source = 'email:work:abc:123'
    prefix = '--source email:work:abc:12f'
    draft = 'draft --body-file body.txt'
    helper = f'python3 {tmp_path}/scripts/reply_email.py'
    for bad in ('email:other:abc:12f', 'email:work:def:12f', 'msg:work:abc:12f',
                'email:work:abc', 'email:work:abc:12f:0', 'email:work:abc:',
                'email:work:abc:12F', 'email:work:abc:12g', 'email:work:abc:12f\n'):
        with pytest.raises(ValueError):
            tools._command(tmp_path, f'{helper} --source {shlex.quote(bad)} {draft}', source)
    for args in (f'--source={source} {draft}', f'--sour {source} {draft}', f'{prefix} {prefix} {draft}',
                 f'{prefix} {draft} --source {source}', f'{prefix} {draft} --thread',
                 f'{prefix} draft --body-file ../body.txt', f'{prefix} show --body-file body.txt'):
        with pytest.raises(ValueError):
            tools._command(tmp_path, f'{helper} {args}', source)
    with pytest.raises(ValueError):
        tools._command(tmp_path, f'{helper} {prefix} {draft}', 'msg:slack:T:D:1')
    with pytest.raises(ValueError):
        tools._command(tmp_path, f'python3 {tmp_path}/scripts/email_monitor.py {prefix} show --account work --message 123', source)


def test_helper_commands_rebuilt_and_confined(tmp_path, monkeypatch):
    from hermes_cli import kanban_reply_tools as tools
    monkeypatch.setattr(tools, 'get_default_hermes_root', lambda **kw: tmp_path)
    guard = tools.draft_guard(tmp_path, 'msg:slack:T:D:1')
    show = f'python3 {tmp_path}/scripts/message_monitor.py show --source-key slack:T:D --last-messages-file '
    def terminal(command):
        return SimpleNamespace(name='terminal', arguments=json.dumps({'command': command, 'background': True}))
    assert not guard(terminal(show + '../other.json'))
    assert not guard(terminal(show + 'msgs.json && git push'))
    call = terminal(show + 'msgs.json')
    assert guard(call)
    args = json.loads(call.arguments)
    assert 'background' not in args and shlex.split(args['command'])[-1] == str(tmp_path / 'msgs.json')
    assert guard(SimpleNamespace(name='write_file', arguments={'path': 'body.txt', 'content': 'draft'}))
    assert guard(SimpleNamespace(name='action_item_add', arguments={'kind': 'send_message'}))
    draft = terminal(f'python3 {tmp_path}/scripts/reply_email.py draft --body-file body.txt')
    assert not guard(draft)
    source = 'email:work:abc:123'
    assert tools.draft_guard(tmp_path, source)(draft)
    assert shlex.split(json.loads(draft.arguments)['command'])[-2:] == ['--source', source]


def test_emit_flags_exact_and_email_show_bound_to_card(tmp_path, monkeypatch):
    """`--flag=value`, abbreviations and foreign mail ids must not reach the helpers."""
    from hermes_cli import kanban_reply_tools as tools
    monkeypatch.setattr(tools, 'get_default_hermes_root', lambda **kw: tmp_path)
    guard = tools.draft_guard(tmp_path, 'email:work:thr:msg1')

    def terminal(command):
        return SimpleNamespace(name='terminal', arguments=json.dumps({'command': command}))
    emit = f'python3 {tmp_path}/scripts/action_item.py emit-message --channel slack --account T '
    base = '--conversation D --contact-handle U --last-inbound-at 2026-12-19T00:00:00Z --ask a --why w --risk low --risk-note n '
    for bad in ('--messages-file=/etc/hosts --draft-file d.txt', '--messages /etc/hosts --draft-file d.txt',
                '--messages-file /etc/hosts --draft-file d.txt', '--messages-file m.json --draft-file d.txt --draft-fil x',
                '--messages-file m.json --draft-file d.txt --unknown x', '--messages-file m.json --draft-file d.txt stray'):
        assert not guard(terminal(emit + base + bad)), bad
    ok = terminal(emit + base + '--messages-file m.json --draft-file d.txt --tool-args --title t')
    assert guard(ok)
    assert str(tmp_path / 'm.json') in json.loads(ok.arguments)['command']
    show = f'python3 {tmp_path}/scripts/email_monitor.py show '
    assert guard(terminal(show + '--account work --message msg1 --thread'))
    for bad in ('--account work --message other', '--account personal --message msg1', '--message msg1 --account work',
                '--account work --message msg1 --message=other', '--account=work --message msg1'):
        assert not guard(terminal(show + bad)), bad
