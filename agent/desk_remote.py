"""The model loop of a whole-agent card, on the other machine (``python -m agent.managed_worker --remote-agent``).

It never opens the board or the session database and holds none of the main Mac's memory, skill or
settings files. The desk (``agent.desk_worker``) answers every call it makes: session history, the
system prompt text, each hook before a local tool runs, and every tool that lives on the main Mac.
"""
import contextvars
import json
import logging
import os
import sys
import threading
import time

from agent import desk_protocol as dp

logger = logging.getLogger(__name__)

# A path whose directory does not exist: a kanban tool that tried to open the board here fails
# instead of creating an empty one (decision 9).
NO_BOARD = '/nonexistent-whole-agent/kanban.db'
# How often the remote tells the desk it is working (the desk turns it into board heartbeats).
ACTIVITY_S = 5.0
# Blocking a tool on a broken guard answer carries this text so the model and the log say why.
GUARD_DOWN = 'whole-agent guard unavailable: the tool did not run'


class RemoteStore:
    """``session_db`` of the remote agent: every call is answered by the main Mac's store."""

    def __init__(self, peer):
        self._peer = peer

    def append_messages_batch(self, session_id, messages, *args, **kwargs):
        reply = self._peer.call('store', method='append_messages_batch', args=[session_id, messages, *args],
                                kwargs=kwargs)
        for original, saved in zip(messages, reply['rows'], strict=True):
            original.clear()
            original.update(saved)
        return reply['count']

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)

        def call(*args, **kwargs):
            return self._peer.call('store', method=name, args=list(args), kwargs=kwargs)
        return call


class Remote:
    """State shared by the patched seams of this process."""

    def __init__(self, peer, commands_at_desk=False):
        self.peer = peer
        self.commands_at_desk = commands_at_desk
        self.agent = None
        # A concurrent identical call must not take another thread's host route.
        self.grant = threading.local()
        self._activity_sent = 0.0

    def guard(self, name, args, **context):
        """``(block_message, modified_args)`` from the desk's hooks; any failure blocks the tool."""
        self.grant.value = None
        if not dp.tool_route(name, self.commands_at_desk):
            return dp.refusal(name, self.commands_at_desk), None
        try:
            reply = self.peer.call('guard', timeout=dp.GUARD_TIMEOUT_S, name=name, args=dp.jsonable(args),
                                   context=dp.jsonable(context))
            if isinstance(reply, dict) and reply.get('blocked'):
                return str(reply['blocked']), None
            if (not isinstance(reply, dict) or set(reply) != {'args', 'ticket'}
                    or not isinstance(reply['args'], dict) or not isinstance(reply['ticket'], str)
                    or not reply['ticket'] or self.peer.lost.is_set()):
                raise ValueError('broken guard answer')
            self.grant.value = self._key(name, reply['args']), reply['ticket']
            return None, reply['args']
        except Exception as exc:  # health: allow BLE001 -- a guard that cannot answer blocks the action
            logger.warning('guard failed for %s: %s', name, exc)
            return f'{GUARD_DOWN} ({name})', None


    @staticmethod
    def _key(name, args):
        return name, json.dumps(args, sort_keys=True, default=str)

    def ticket_for(self, name, args):
        grant = getattr(self.grant, 'value', None)
        self.grant.value = None
        if grant and grant[0] == self._key(name, dp.jsonable(args)) and not self.peer.lost.is_set():
            return grant[1]
        return None

    def activity(self):
        now = time.monotonic()
        if now - self._activity_sent >= ACTIVITY_S:
            self._activity_sent = now
            try:
                self.peer.send({'type': 'activity'})
            except (OSError, ValueError):
                pass


def _install_seams(remote):
    """Route hooks, middleware, desk tools and the refusal list through the desk (decisions 6-8)."""
    from hermes_cli import middleware
    from hermes_cli import plugins
    import model_tools
    from tools import kanban_tools
    from agent import inline_tool_executors

    if remote.commands_at_desk:
        from agent import conversation_loop, tool_executor
        # Validation can reject unknown names before dispatch. Keep the same hand-back advice there.
        conversation_loop._invalid_tool_name_error_content = lambda name, valid: dp.refusal(name, True)
        # Only the desk has the owning profile's full catalog. Resolve and guard deferred calls there.
        tool_executor._unwrap_tool_search_call = lambda agent, name, args, **kw: (name, args, None)

    def pre_tool_call(tool_name, args, **context):
        return remote.guard(tool_name, args, **context)

    def request_middleware(tool_name, args, **context):
        reply = remote.peer.call('request_mw', name=tool_name, args=dp.jsonable(args), context=dp.jsonable(context))
        return middleware.RequestMiddlewareResult(payload=reply['payload'], original_payload=reply['original'],
                                                  changed=bool(reply['changed']), trace=list(reply['trace']))

    def llm_request(request, **context):
        # review-depth reads the board on the main Mac. Avoid round-tripping unchanged provider objects.
        reply = remote.peer.call('llm_mw', request=dp.jsonable(request), context=dp.jsonable(context))
        changed = reply['request'] is not None
        return middleware.RequestMiddlewareResult(reply['request'] if changed else request, request,
                                                  changed, reply['trace'])

    middleware.apply_llm_request_middleware = llm_request
    plugins._dispatch_pre_tool_call_hooks = pre_tool_call
    plugins.has_hook = lambda hook_name: remote.peer.call('has_hook', name=hook_name)
    plugins.invoke_hook = lambda hook_name, **kw: remote.peer.call('hook', name=hook_name, context=dp.jsonable(kw))
    middleware.apply_tool_request_middleware = request_middleware
    # The activity bridge reads the board and steers comments at the desk, never here.
    kanban_tools.heartbeat_current_worker_from_env = lambda: remote.activity() or False
    kanban_tools.inject_new_comments_from_env = lambda agent: False

    original = model_tools.handle_function_call

    def handle_function_call(function_name, function_args, *args, **kwargs):
        name = model_tools._LEGACY_TOOL_ALIASES.get(function_name, function_name)
        route = dp.tool_route(name, remote.commands_at_desk)
        if route is None:
            return json.dumps({'error': dp.refusal(name, remote.commands_at_desk)})
        # Nested calls from the code kernel enter here, without the outer executor's hooks.
        if not kwargs.get('skip_pre_tool_call_hook'):
            function_args = request_middleware(name, function_args).payload
            block, function_args = remote.guard(name, function_args)
            if block is not None:
                return json.dumps({'error': block})
            kwargs.update(skip_pre_tool_call_hook=True, skip_tool_request_middleware=True)
        ticket = remote.ticket_for(name, function_args)
        if not ticket:
            return json.dumps({'error': f'{GUARD_DOWN} ({name})'})
        if route == 'remote' and ticket == 'remote':
            return original(function_name, function_args, *args, **kwargs)
        return remote.peer.call('tool', timeout=dp.TOOL_TIMEOUT_S, name=name, args=dp.jsonable(function_args),
                                ticket=ticket, kwargs=dp.jsonable(_plain_kwargs(args, kwargs)))
    model_tools.handle_function_call = handle_function_call

    def desk_inline(name):
        return lambda agent, args, ctx: handle_function_call(name, args, skip_pre_tool_call_hook=True)
    for name in ('memory', 'session_search'):
        inline_tool_executors.INLINE_TOOL_EXECUTORS[name] = desk_inline(name)


def _plain_kwargs(args, kwargs):
    """The call's JSON-able keyword arguments (positional ones follow ``handle_function_call``'s order)."""
    names = ('task_id', 'tool_call_id', 'session_id', 'turn_id', 'api_request_id', 'user_task', 'enabled_tools')
    keep = names + ('enabled_toolsets', 'disabled_toolsets', 'tool_request_middleware_trace')
    return {**dict(zip(names, args)), **{k: v for k, v in kwargs.items() if k in keep}}


def _keep_allowed_tools(agent, peer, commands_at_desk=False):
    """Offer only tools this machine or the desk can serve; everything else stays refused at dispatch."""
    agent.tools = [] if commands_at_desk else [
        t for t in (agent.tools or []) if dp.tool_route(t['function']['name']) == 'remote']
    agent.tools.extend(peer.call('schemas'))
    agent.valid_tool_names = {t['function']['name'] for t in agent.tools}


def _bind_claude(token):
    """DirectSDK accepts a private env for its child. Never mutate the worker's environment."""
    if not token:
        return
    from agent import agent_runtime_helpers as helpers
    original = helpers._provider_supplied_client

    def client(agent, kwargs):
        if agent.provider == 'claude-subscription-directsdk-experimental':
            env = dict(kwargs.get('env') or os.environ)
            env['CLAUDE_CODE_OAUTH_TOKEN'] = token
            kwargs = dict(kwargs, env=env)
        return original(agent, kwargs)
    helpers._provider_supplied_client = client


def _bind_command_env(peer):
    """Do not put the read-only credential in the worker environment or the terminal snapshot."""
    from tools.environments import local
    make_env = local._make_run_env
    excluded = local.LocalEnvironment._snapshot_excluded_passthrough_names

    def command_env(env):
        child = make_env(env)
        child.pop('GH_TOKEN', None)
        token = peer.call('command_env').get('GH_TOKEN')
        if token:
            child['GH_TOKEN'] = token
        return child

    local._make_run_env = command_env
    local.LocalEnvironment._snapshot_excluded_passthrough_names = lambda self: (*excluded(self), 'GH_TOKEN')


def _bind_env(bootstrap):

    os.environ.update({k: str(v) for k, v in bootstrap['env'].items()})
    os.environ['HERMES_KANBAN_DB'] = NO_BOARD
    os.environ['HERMES_HOME'] = bootstrap['home']
    os.environ['HERMES_GATEWAY_SESSION'] = '1'
    os.chdir(bootstrap['cwd'])


def _construct(frame, policy, store, peer, remote):
    from agent import managed_worker as mw
    from gateway.session_worker_construct import checkpoint_agent_kwargs, construct_kwargs, routing_agent_kwargs
    from run_agent import AIAgent
    construct = {'ephemeral_system_prompt': policy.skills_prompt, **construct_kwargs(frame)}

    def event(kind):
        return lambda *a: peer.send({'type': 'event', 'kind': kind,
                                     'data': mw.tool_frame(*a) if kind != 'delta' else {'text': a[0]}})
    agent = mw._construct_agent(frame, AIAgent, policy, model=policy.model, provider=policy.provider,
        base_url=policy.base_url, api_key=None, session_db=store, session_id=frame['scope']['session_id'],
        enabled_toolsets=list(policy.toolsets), max_iterations=policy.max_turns,
        reasoning_config=policy.reasoning_config,
        platform=policy.platform if policy.source in ('tool', 'oneshot') else policy.source,
        gateway_session_key=frame['route'], user_id=frame['user_id'], chat_id=frame['chat_id'],
        # The prompt is built at the desk from the main Mac's files; nothing of them is read here.
        skip_context_files=True, load_soul_identity=False, skip_memory=True, skip_background_review=True,
        quiet_mode=True, pass_session_id=policy.pass_session_id,
        **checkpoint_agent_kwargs(policy.config()), **construct,
        **routing_agent_kwargs(policy.config(), policy.model, policy.provider, policy.base_url),
        stream_delta_callback=lambda text: event('delta')(text) if text else None,
        tool_start_callback=lambda call_id, name, args: event('tool.start')(call_id, name, args),
        tool_complete_callback=lambda call_id, name, args, result: event('tool.complete')(call_id, name, args, result))
    _keep_allowed_tools(agent, peer, remote.commands_at_desk)
    remote.agent = agent
    return agent


def _answer(remote, store, frame):
    agent = remote.agent
    op = frame['op']
    if op == 'turn':
        history = store.get_messages_as_conversation(agent.session_id)
        result = agent.run_conversation(frame['text'], conversation_history=history,
                                        turn_author=frame.get('turn_author'))
        result = {k: v for k, v in result.items() if k != 'messages'} if isinstance(result, dict) else result
        return {'result': dp.jsonable(result), 'input_tokens': getattr(agent, 'session_prompt_tokens', 0) or 0,
                'output_tokens': getattr(agent, 'session_completion_tokens', 0) or 0}
    if op == 'retire':
        from agent.managed_worker import retire_agent
        from agent.title_generator import wait_for_title_upgrades
        retire_agent(agent)
        wait_for_title_upgrades()  # the title thread bills through the desk's store: it lands before finish
        return None
    if op == 'steer':
        return bool(agent.steer(frame['text']))
    raise ValueError(f'unknown op {op}')


def _watch_silence(peer, limit):
    """End this process and its group when the desk stops showing signs of life (decision 13)."""
    from agent.managed_worker import exit_with_own_group

    def watch():
        while True:
            time.sleep(min(1.0, limit / 4))
            # A closed pipe is not silence: main() ends the group cleanly then, so the desk can confirm it.
            if not peer.lost.is_set() and time.monotonic() - peer.last_seen > limit:
                logger.error('desk silent or gone; ending the remote agent')
                exit_with_own_group()
    threading.Thread(target=watch, name='desk-silence', daemon=True).start()


def main():
    from agent.managed_worker import WorkerChannel, read_frame
    if os.name != 'nt' and os.getpgrp() != os.getpid():
        os.setsid()  # become a group leader so exit_with_own_group takes the whole process group
    out = os.fdopen(os.dup(sys.stdout.fileno()), 'wb', buffering=0)  # windows-footgun: ok — binary frames
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    channel = WorkerChannel(out)
    logging.basicConfig(stream=sys.stderr, level=logging.INFO)
    channel.send('hello', pid=os.getpid())
    bootstrap = read_frame(sys.stdin.buffer)
    frame = bootstrap['frame']
    from agent.managed_worker import bind_worker_policy
    bind_worker_policy(frame)  # before any runtime import, as the managed worker does
    _bind_env(bootstrap)
    _bind_claude(bootstrap.pop('secrets').get('CLAUDE_CODE_OAUTH_TOKEN'))
    peer = dp.Peer(sys.stdin.buffer, lambda f: channel.send(f.pop('type'), **f))
    store = RemoteStore(peer)
    remote = Remote(peer, bootstrap.get('commands_at_desk') is True)
    _install_seams(remote)
    if not remote.commands_at_desk:
        _bind_command_env(peer)
    from gateway.session_policy import restore_policy, policy_scope
    policy = restore_policy(frame['policy'])
    peer._on_frame = lambda f: (f.get('type') == 'stop' and remote.agent is not None and _stop(remote.agent))
    with policy_scope(policy):
        # Calls run on pool threads: each gets a copy of the policy scope (cwd, terminal) bound here.
        scoped = contextvars.copy_context()
        peer._on_call = lambda f: scoped.copy().run(_answer, remote, store, f)
        # Construction reads the session title synchronously through RemoteStore.
        peer.start()
        _watch_silence(peer, bootstrap['silence_limit_s'])
        agent = _construct(frame, policy, store, peer, remote)
        agent._build_system_prompt = lambda system_message=None: peer.call(
            'prompt', system_message=system_message, tools=dp.jsonable(agent.tools))
        channel.send('ready', pid=os.getpid())
        peer.lost.wait()
    end_group_cleanly()


def end_group_cleanly():
    """The desk closed the pipe: end every other process of this group, then exit 0.

    Exit 0 is how the desk learns the group is really gone (its fence ends early); when anything in
    the group survives, exit 1 so the fence keeps holding the card until its time runs out.
    """
    import signal
    import subprocess
    if os.name == 'nt' or os.getpgrp() != os.getpid():
        os._exit(1)
    signal.signal(signal.SIGTERM, lambda *_: None)  # a handler, not SIG_IGN: children must not inherit "ignore"
    me = os.getpid()
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for _ in range(10):
            probe = subprocess.run(['pgrep', '-g', str(me)], capture_output=True, text=True, check=False,
                                   timeout=5)
            # macOS pgrep excludes ancestors, so 1 (no matches) is the normal clean result there.
            if probe.returncode not in (0, 1):
                os._exit(1)
            found = probe.stdout.split()
            others = [int(p) for p in found if int(p) != me]
            if not others:
                os._exit(0)
            for pid in others:
                try:
                    os.kill(pid, sig)
                except ProcessLookupError:
                    pass
            time.sleep(0.2)
    os._exit(1)


def _stop(agent):
    from agent.interrupt_compat import request_hard_interrupt
    request_hard_interrupt(agent)
    return True


if __name__ == '__main__':
    raise SystemExit(main())
