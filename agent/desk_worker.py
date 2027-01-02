"""The desk: the main Mac's half of a whole-agent card (``python -m agent.desk_worker --plan JSON``).

To the gateway it is the managed worker (same pipe, same frames, own pid and birth). It runs the
board side of the turn with today's code, and starts ``agent.managed_worker --remote-agent`` on the
other machine over SSH, where the model loop runs. It never imports ``run_agent``.
"""
import concurrent.futures
import contextlib
import contextvars
import json
import logging
import os
import shlex
import subprocess
import sys
import threading
import time
import uuid

from agent import desk_protocol as dp

logger = logging.getLogger(__name__)

READY_TIMEOUT_S = 90
# Only the desk may settle the gateway's execution.
STORE_DENIED = frozenset({'finish', 'close', 'adopt', 'rpc'})


class ProxyAgent:
    """What ``run_worker_turns`` sees as the agent: each turn is one call to the remote loop."""

    def __init__(self, peer, store, session_id):
        self._peer, self._session_db, self.session_id = peer, store, session_id
        self.session_prompt_tokens = self.session_completion_tokens = 0
        self.provider = self.model = None

    def run_conversation(self, text, conversation_history=None, turn_author=None, **_):
        reply = self._peer.call('turn', timeout=None, text=text, turn_author=turn_author)
        self.session_prompt_tokens = reply['input_tokens']
        self.session_completion_tokens = reply['output_tokens']
        return reply['result']

    def steer(self, note):
        return bool(self._peer.call('steer', text=note))

    def hard_interrupt(self, message=None):
        with contextlib.suppress(OSError, ValueError):
            self._peer.send({'type': 'stop'})


class PromptAgent:
    """Just enough of an agent for ``agent.system_prompt`` to read: the desk builds the text from the
    main Mac's own memory, skill and context files and sends only the result (decision 11)."""

    def __init__(self, policy, session_id, tools):
        from datetime import datetime
        config = policy.config()
        self.model, self.provider = policy.model, policy.provider
        self.platform = policy.platform if policy.source in ('tool', 'oneshot') else policy.source
        self.session_id, self.session_start = session_id, datetime.now()
        self.tools = tools
        self.valid_tool_names = {t['function']['name'] for t in tools}
        self.skip_context_files = policy.ignore_rules
        self.load_soul_identity = not policy.ignore_rules
        self.pass_session_id = policy.pass_session_id
        self._tool_use_enforcement = config.get('agent', {}).get('tool_use_enforcement', 'auto')
        self._execution_guidance = config.get('agent', {}).get('execution_guidance', 'auto')
        self._memory_manager = None
        self._memory_store, self._memory_enabled, self._user_profile_enabled = None, False, False
        if not policy.ignore_rules:
            self._load_memory(config)

    def _load_memory(self, config):
        from tools.memory_tool import MemoryStore, get_builtin_memory_config, get_builtin_memory_store_flags
        mem = get_builtin_memory_config(config)
        self._memory_enabled, self._user_profile_enabled = get_builtin_memory_store_flags(config)
        if self._memory_enabled or self._user_profile_enabled:
            self._memory_store = MemoryStore(
                memory_char_limit=mem.get('memory_char_limit', 2200), user_char_limit=mem.get('user_char_limit', 1375),
                memory_enabled=self._memory_enabled, user_profile_enabled=self._user_profile_enabled)
            self._memory_store.load_from_disk()

    def _emit_diagnostic_status(self, message):
        logger.info('prompt: %s', message)


class Desk:
    """The handlers for the remote agent's calls, each run with the card's policy scope bound."""

    def __init__(self, frame, policy, store, peer_box, *, commands_at_desk=False):
        self.commands_at_desk = commands_at_desk
        self.frame, self.policy, self.store = frame, policy, store
        self.peer_box = peer_box
        self.tickets = {}
        self.lock = threading.Lock()

    def handle(self, frame):
        return getattr(self, 'op_' + str(frame.get('op')))(frame)

    def op_store(self, frame):
        name = frame['method']
        if name.startswith('_') or name in STORE_DENIED or name == 'rpc':
            raise ValueError(f'store method {name} is not available to the remote agent')
        result = getattr(self.store, name)(*frame['args'], **frame['kwargs'])
        if name == 'append_messages_batch':
            # The owner stamps row ids in place. Mirror those stamps across the JSON boundary.
            return {'count': result, 'rows': frame['args'][1]}
        return result

    def op_llm_mw(self, frame):
        from hermes_cli.middleware import apply_llm_request_middleware
        result = apply_llm_request_middleware(frame['request'], **frame['context'])
        return {'request': result.payload if result.changed else None, 'trace': result.trace}

    def op_schemas(self, frame):
        # Profile plugins such as action items exist only at the desk. Include deferred schemas too.
        from model_tools import get_tool_definitions
        tools = get_tool_definitions(enabled_toolsets=list(self.policy.toolsets), quiet_mode=True,
                                     skip_tool_search_assembly=True)
        if self.commands_at_desk:
            # Include the session's bridge schemas as well as its concrete deferred tools.
            assembled = get_tool_definitions(enabled_toolsets=list(self.policy.toolsets), quiet_mode=True)
            names = {t['function']['name'] for t in tools}
            tools = tools + [t for t in assembled if t['function']['name'] not in names]
        return [t for t in tools if dp.tool_route(t['function']['name'], self.commands_at_desk) == 'desk']

    def op_command_env(self, frame):
        if self.commands_at_desk:
            return {}
        # As in SSHEnvironment, look up just the configured read-only credential for each spawn.
        from tools.environments.remote_common import load_hermes_env_vars, resolve_passthrough_env
        name = json.loads(self.policy.terminal_json).get('TERMINAL_SSH_TOKEN_NAME')
        if not name:
            return {}
        values, _ = resolve_passthrough_env(explicit_forward=[name], hermes_env_loader=load_hermes_env_vars)
        return {'GH_TOKEN': values[name]} if values.get(name) else {}

    def op_guard(self, frame):
        """Hooks fire here, before the action. An exception is an error reply, which blocks the tool there."""
        from hermes_cli.plugins import _dispatch_pre_tool_call_hooks
        from tools.terminal_scope import hook_runs_locally
        name, args = frame['name'], frame['args']
        route = dp.tool_route(name, self.commands_at_desk)
        if self.commands_at_desk and not route:
            return {'blocked': dp.refusal(name, True)}
        block, modified = _dispatch_pre_tool_call_hooks(name, args, **frame['context'])
        if block is not None:
            return {'blocked': block}
        final = modified if modified is not None else args
        reply = {'args': dp.jsonable(final), 'ticket': 'remote'}
        if route == 'desk' or (name == 'terminal' and hook_runs_locally(final)):
            # A hook sent this command to the main Mac: the remote gets a one-use ticket, never the route.
            ticket = uuid.uuid4().hex
            with self.lock:
                self.tickets[ticket] = (name, final)
            reply['ticket'] = ticket
        return reply

    def op_has_hook(self, frame):
        from hermes_cli.plugins import has_hook
        return has_hook(frame['name'])

    def op_hook(self, frame):
        from hermes_cli.plugins import invoke_hook
        return invoke_hook(frame['name'], **frame['context'])

    def op_request_mw(self, frame):
        from hermes_cli.middleware import apply_tool_request_middleware
        result = apply_tool_request_middleware(frame['name'], frame['args'], **frame['context'])
        return {'payload': result.payload, 'original': result.original_payload, 'changed': result.changed,
                'trace': result.trace}

    def op_tool(self, frame):
        """Run a tool at the desk with today's code: a desk-side tool, or a ticketed main-Mac command."""
        name, args = frame['name'], frame['args']
        ticket = frame.get('ticket')
        if ticket:
            with self.lock:
                held = self.tickets.pop(ticket, None)
            if held is None or held[0] != name:
                raise ValueError('unknown ticket')
            args = held[1]
        else:
            raise ValueError(dp.refusal(name, self.commands_at_desk))
        if self.commands_at_desk and name == 'tool_call':
            return self._bridge(args, frame.get('kwargs', {}))
        if name in ('memory', 'session_search'):
            return self._inline(name, args)
        import model_tools
        logger.info('desk ran %s', name)
        return model_tools.handle_function_call(name, args, skip_pre_tool_call_hook=True,
                                                skip_tool_request_middleware=True, **frame.get('kwargs', {}))

    def _bridge(self, args, kwargs):
        """The wrapper's ticket never authorizes the underlying action. Resolve scope and guard it afresh."""
        import model_tools
        from hermes_cli.middleware import apply_tool_request_middleware
        from tools.tool_search import normalize_tool_call_entries
        entries, error = normalize_tool_call_entries(args)
        if error:
            return json.dumps({'error': error})
        for entry in entries:
            if not dp.tool_route(entry['name'], True):
                return json.dumps({'error': dp.refusal(entry['name'], True)})
        result, target = model_tools._dispatch_bridge_tool('tool_call', args, list(self.policy.toolsets), None)
        if not target:
            return result
        name, payload = target
        context = {k: kwargs[k] for k in ('task_id', 'session_id', 'turn_id', 'tool_call_id', 'api_request_id')
                   if k in kwargs}
        payload = apply_tool_request_middleware(name, payload, **context).payload
        grant = self.op_guard(dict(name=name, args=payload, context=context))
        if 'blocked' in grant:
            return json.dumps({'error': grant['blocked']})
        return self.op_tool(dict(name=name, args=payload, ticket=grant['ticket'], kwargs=kwargs))

    def _inline(self, name, args):
        """``memory`` and ``session_search`` read the main Mac's own stores."""
        from agent.inline_tool_executors import INLINE_TOOL_EXECUTORS
        agent = PromptAgent(self.policy, self.frame['scope']['session_id'], [])
        agent._get_session_db_for_recall = lambda: self._recall_db()
        agent._build_memory_write_metadata = lambda **kw: {}
        return INLINE_TOOL_EXECUTORS[name](agent, args, None)

    def _recall_db(self):
        from hermes_state import SessionDB
        return SessionDB()

    def op_prompt(self, frame):
        from agent.system_prompt import build_system_prompt
        agent = PromptAgent(self.policy, self.frame['scope']['session_id'], frame['tools'])
        return build_system_prompt(agent, frame.get('system_message'))


def ssh_command(plan, terminal):
    """The SSH command that starts the remote agent; keep-alive gives up after five minutes."""
    target = f"{plan['user']}@{plan['host']}"
    cmd = ['ssh', '-oControlPath=none', '-oBatchMode=yes', '-oConnectTimeout=10', *dp.SSH_KEEPALIVE]
    if terminal.get('TERMINAL_SSH_KEY'):
        cmd += ['-i', terminal['TERMINAL_SSH_KEY']]
    if str(terminal.get('TERMINAL_SSH_PORT', '22')) != '22':
        cmd += ['-p', str(terminal['TERMINAL_SSH_PORT'])]
    remote = (f"cd {shlex.quote(plan['repo'])} && exec env HERMES_HOME={shlex.quote(plan['home'])} "
              f"{shlex.quote(plan['python'])} -m agent.managed_worker --remote-agent")
    return [*cmd, target, remote]


def remote_bootstrap(frame, plan, policy, secrets):
    """What the other machine is told: the assignment without anything that looks like a secret."""
    sent = {k: frame[k] for k in ('user_id', 'chat_id', 'ignore_user_config', 'route', 'safe_mode')}
    sent['policy'] = dict(frame['policy'])
    sent['home'] = plan['home']
    sent['api_key'] = None
    sent['scope'] = {'session_id': frame['scope']['session_id']}
    pol = sent['policy']
    for key in ('config_json', 'client_env_json', 'request_json', 'terminal_json'):
        if isinstance(pol.get(key), str):
            pol[key] = json.dumps(dp.strip_secrets(json.loads(pol[key])))
    pol['config_secret_ref'] = pol['client_env_rules_json'] = None
    pol['credential_ref'] = pol['editor_mcp_json'] = pol['client_env_json'] = None
    config = json.loads(pol['config_json'])
    pol['config_json'] = json.dumps({k: config[k] for k in ('model', 'agent', 'compression', 'approvals',
        'reasoning', 'tool_search', 'display', 'security') if k in config})
    terminal = json.loads(pol['terminal_json'])
    for key in [k for k in terminal if k.startswith('TERMINAL_SSH')]:
        del terminal[key]
    terminal.update(TERMINAL_ENV='local', TERMINAL_CWD=plan['cwd'])
    pol['terminal_json'] = json.dumps(terminal)
    pol['cwd'] = plan['cwd']
    context = json.loads(pol.get('kanban_json') or 'null') or {}
    pol['kanban_json'] = None
    exports = dp.strip_secrets(json.loads(json.loads(policy.terminal_json).get('TERMINAL_SSH_EXPORTS') or '{}'))
    env = {k: exports[k] for k in ('PATH', 'TMPDIR', 'HERMES_REMOTE_COMMANDS', 'GIT_AUTHOR_NAME',
           'GIT_AUTHOR_EMAIL', 'GIT_COMMITTER_NAME', 'GIT_COMMITTER_EMAIL') if k in exports}
    env.update({'HERMES_KANBAN_TASK': context.get('task_id', ''), 'HERMES_KANBAN_BOARD': context.get('board', ''),
           'HERMES_KANBAN_RUN_ID': str(context.get('run_id', '')), 'HERMES_PROFILE': context.get('profile', ''),
           'HERMES_SESSION_SOURCE': 'kanban', 'HERMES_KANBAN_WORKSPACE': plan['cwd']})
    secrets = {k: secrets[k] for k in dp.SECRET_NAMES if k in secrets}
    return {'frame': sent, 'cwd': plan['cwd'], 'home': plan['home'], 'env': env, 'secrets': secrets,
            'silence_limit_s': dp.SILENCE_LIMIT_S, 'commands_at_desk': plan.get('commands_at_desk') is True}


def claude_token(policy):
    """The profile's private setting that becomes the Claude token on the other machine, if any."""
    if policy.provider != 'claude-subscription-directsdk-experimental':
        return {}
    from hermes_cli.config import load_env
    value = (load_env() or {}).get(dp.CLAUDE_TOKEN_SETTING)
    return {'CLAUDE_CODE_OAUTH_TOKEN': value} if isinstance(value, str) and value else {}


class RemoteProcess:
    """The SSH child: its stdout carries frames, its stderr goes to our own (the gateway redacts it)."""

    def __init__(self, cmd):
        self.process = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        start_new_session=True)
        self.lock = threading.Lock()
        threading.Thread(target=self._drain, name='desk-stderr', daemon=True).start()

    def _drain(self):

        for line in self.process.stderr:
            sys.stderr.buffer.write(line)
            sys.stderr.buffer.flush()

    def send(self, frame):
        from agent.managed_worker import encode_frame
        data = encode_frame(frame)
        with self.lock:
            self.process.stdin.write(data)
            self.process.stdin.flush()

    def close(self):
        for stream in (self.process.stdin,):
            with contextlib.suppress(OSError, ValueError):
                stream.close()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        return self.process.returncode


def execute_desk(frame, channel, plan):
    from agent import managed_worker as mw
    mw.bind_worker_policy(frame)
    # The gateway overlays the owning profile's private settings on the worker environment.
    # Read the Claude secret from that profile's file only; host tools and SSH must not inherit it.
    os.environ.pop(dp.CLAUDE_TOKEN_SETTING, None)
    os.environ.pop('CLAUDE_CODE_OAUTH_TOKEN', None)
    from agent.runtime_session_store import RuntimeSessionStore, WorkerRPC
    scope = dict(frame['scope'])
    rpc = WorkerRPC(frame['home'])
    adopted = rpc('worker.adopt', **{k: v for k, v in scope.items() if k != 'epoch'})
    if adopted['owner_epoch'] != scope['epoch']:
        raise RuntimeError('stale_epoch')
    store = RuntimeSessionStore(rpc, scope, mw.outbox_dir(frame['home'], scope['execution_id']), adopted)
    from gateway.session_kanban import bind_worker_context
    bind_worker_context(frame)
    from agent import shell_hooks
    shell_hooks.FORCE_FAIL_CLOSED = True  # decision 8: a guard that cannot answer stops the action
    from gateway.session_policy import policy_scope, register_worker_hooks, restore_policy
    policy = restore_policy(frame['policy'])
    register_worker_hooks(policy)
    from tools.approval_context import set_current_session_key
    set_current_session_key(frame['route'])
    os.environ['HERMES_GATEWAY_SESSION'] = '1'
    controls = mw.WorkerControls(channel, frame['route'])
    from tools.approval import register_gateway_notify
    register_gateway_notify(frame['route'], controls.approval)
    from hermes_cli.kanban_whole_agent import write_fence
    context = json.loads(policy.kanban_json)
    remote = None
    try:
        with policy_scope(policy):
            scoped = contextvars.copy_context()
            desk = Desk(frame, policy, store, None, commands_at_desk=plan.get('commands_at_desk') is True)
            remote = RemoteProcess(ssh_command(plan, json.loads(policy.terminal_json)))
            write_fence(context['task_id'], context['run_id'], plan['machine'])
            peer, link = start_link(remote, desk, scoped, channel, frame, plan, policy, context)
            agent = ProxyAgent(peer, store, scope['session_id'])
            link['agent'] = controls.agent = agent  # the activity bridge steers comments into it
            if controls.stopped.is_set():
                agent.hard_interrupt()
            channel.send('ready', pid=os.getpid())
            from hermes_cli.kanban_remote_commands import watch_placement
            watch_placement(policy, controls)
            history = store.get_messages_as_conversation(scope['session_id'])
            from gateway.session_kanban import run_worker_turns
            before = (agent.session_prompt_tokens, agent.session_completion_tokens)
            result = {'provider': policy.provider, 'model': policy.model, **run_worker_turns(agent, frame, history)}
            result['_turn_input_tokens'] = max(0, agent.session_prompt_tokens - before[0])
            result['_turn_output_tokens'] = max(0, agent.session_completion_tokens - before[1])
            peer.call('retire', timeout=60)
            store.flush_token_counts()
            if result.get('final_response') is None and (result.get('interrupted') or result.get('failed')):
                result['final_response'] = ''
            channel.send('result', result=mw.result_frame(result))
            mw.await_owner_finish(controls)
            store.finish()
            channel.send('finished')
    finally:
        gone = False
        if remote is not None:
            # 255 is SSH's own failure: the remote worker may still be alive and ends itself by its limit.
            gone = remote.close() == 0
            write_fence(context['task_id'], context['run_id'], plan['machine'], gone=gone)
        from tools.approval import unregister_gateway_notify
        unregister_gateway_notify(frame['route'])
        try:
            store.close()
        finally:
            with contextlib.suppress(Exception):
                rpc.close()


def start_link(remote, desk, scoped, channel, frame, plan, policy, context):
    """Connect to the remote agent, hand it the assignment and wait until it is ready."""
    from agent.managed_worker import read_frame
    ready = threading.Event()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix='desk-activity')
    box = {}

    def on_frame(message):
        kind = message.get('type')
        if kind == 'ready':
            ready.set()
        elif kind == 'event':
            data = message.get('data') or {}
            channel.send(str(message['kind']), **data)
        elif kind == 'activity':
            pool.submit(scoped.copy().run, _activity, box.get('agent'))

    peer = dp.Peer(remote.process.stdout, remote.send, on_frame=on_frame,
                   on_call=lambda message: scoped.copy().run(desk.handle, message))
    hello = read_frame(remote.process.stdout)
    if hello.get('type') != 'hello':
        raise RuntimeError('remote agent did not introduce itself')
    secrets = claude_token(policy)
    remote.send({'type': 'bootstrap', **remote_bootstrap(frame, plan, policy, secrets)})
    peer.start()
    threading.Thread(target=_ping, args=(peer, context, plan), name='desk-ping', daemon=True).start()
    deadline = time.monotonic() + READY_TIMEOUT_S
    while not ready.wait(0.2):
        if peer.lost.is_set() or time.monotonic() > deadline:
            raise RuntimeError('remote agent did not become ready')
    return peer, box


def _activity(agent):
    """A sign of work on the other machine: the board heartbeat and any new comments, as today."""
    from tools.kanban_tools import heartbeat_current_worker_from_env, inject_new_comments_from_env
    heartbeat_current_worker_from_env()
    if agent is not None:
        inject_new_comments_from_env(agent)


def _ping(peer, context, plan):
    from hermes_cli.kanban_whole_agent import write_fence
    while not peer.lost.wait(dp.PING_S):
        try:
            peer.send({'type': 'ping'})
            write_fence(context['task_id'], context['run_id'], plan['machine'])
        except (OSError, ValueError):
            return


def main(argv=None):
    from agent.managed_worker import WorkerChannel, hello, read_frame, validate_bootstrap
    args = list(sys.argv[1:] if argv is None else argv)
    plan = json.loads(args[args.index('--plan') + 1])
    channel = WorkerChannel(os.fdopen(os.dup(sys.stdout.fileno()), 'wb', buffering=0))  # windows-footgun: ok — binary frames
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    logging.basicConfig(stream=sys.stderr, level=logging.INFO)
    try:
        channel.send('hello', **hello())
        frame = validate_bootstrap(read_frame(sys.stdin.buffer))
        execute_desk(frame, channel, plan)
    except Exception:
        logger.exception('desk failed')
        channel.send('error', reason='managed_worker_failed')
        return 1
    finally:
        channel.stream.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
