"""Rules shared by the desk (main Mac) and the remote agent (the other machine).

Stdlib only: the desk must stay light and never imports ``run_agent``. Frames are the managed
worker's JSON lines (``agent.managed_worker.encode_frame``); the desk and the remote agent add the
request/reply pair below on top of them.

Remote -> desk: ``{"type": "call", "id": n, "op": ..., ...}``; desk -> remote: ``{"type": "reply",
"id": n, "result": ...}`` or ``{"type": "reply", "id": n, "error": "..."}``. ``ping`` is the desk's
sign of life; the remote ends itself when none arrives for ``SILENCE_LIMIT_S``.
"""
import re

# The remote worker ends itself and its process group after this long without any frame from the
# desk; the desk pings every ``PING_S``. SSH gives up after ServerAliveInterval * CountMax = 300 s.
SILENCE_LIMIT_S = 360
PING_S = 30
SSH_KEEPALIVE = ('-o', 'ServerAliveInterval=30', '-o', 'ServerAliveCountMax=10')
# A card may not start again until the old worker is confirmed gone or this long after the last sign
# (the silence limit plus one minute, so there are never two writers).
FENCE_S = SILENCE_LIMIT_S + 60

# The only tools the model loop runs on the other machine.
REMOTE_TOOLS = frozenset({'terminal', 'process_manage', 'read_file', 'write_file', 'patch', 'search_files',
                          'execute_code', 'vision_analyze'})
# Tools that run at the desk with today's code (they need the board, memory, skills or session history).
DESK_TOOLS = frozenset({'notify_jack', 'memory', 'session_search', 'skill_view', 'skills_list', 'skill_manage'})
DESK_TOOL_PREFIXES = ('kanban_', 'action_item_')
DESK_EXTRAS = frozenset({'web_search', 'web_extract', 'tool_search', 'tool_describe', 'tool_call', 'browser_exec'})

# The only secret names a run may send, and only through the SSH pipe.
SECRET_NAMES = ('CLAUDE_CODE_OAUTH_TOKEN',)
# Profile-private setting whose value becomes CLAUDE_CODE_OAUTH_TOKEN in the Claude process only.
CLAUDE_TOKEN_SETTING = 'HERMES_REMOTE_CLAUDE_TOKEN'


class DeskLinkLost(RuntimeError):
    """The pipe to the desk closed or went silent: nothing may run on a guess."""


def tool_route(name, commands_at_desk=False):
    """``'remote'``, ``'desk'`` or None (refused). An allow-list: a tool on no list never runs."""
    if commands_at_desk and (name in REMOTE_TOOLS or name in DESK_EXTRAS):
        return 'desk'
    if name in REMOTE_TOOLS:
        return 'remote'
    if name in DESK_TOOLS or (isinstance(name, str) and name.startswith(DESK_TOOL_PREFIXES)):
        return 'desk'
    return None


def refusal(name, commands_at_desk=False):
    if commands_at_desk:
        return f"Tool '{name}' is unavailable. Comment and hand the card back with [main-mac-only]."
    return (f"Tool '{name}' is not available in this run: the agent runs on another machine and only the "
            f"terminal, file, code and vision tools plus the board, memory and skill tools are offered.")


_SECRET_KEY = re.compile(r'(token|secret|passw|api[_-]?key|credential|private[_-]?key|auth|bearer)', re.IGNORECASE)
_SECRET_VALUE = re.compile(r'^(sk-|ghp_|gho_|ghs_|github_pat_|xox[abprs]-|Bearer\s|AKIA|eyJ[A-Za-z0-9_-]{20,}\.)')


def strip_secrets(value):
    """Copy of *value* without anything that looks like a secret: a string under a key that names one,
    or a string that starts like a known token. Numbers under such a key (``max_tokens``) stay."""
    if isinstance(value, dict):
        return {k: strip_secrets(v) for k, v in value.items()
                if not (_SECRET_KEY.search(str(k)) and isinstance(v, (str, dict, list)) and v)
                and not (isinstance(v, str) and _SECRET_VALUE.match(v))}
    if isinstance(value, list):
        return [strip_secrets(v) for v in value if not (isinstance(v, str) and _SECRET_VALUE.match(v))]
    return value


# How long the remote agent waits for the desk to answer a guard (hook) call: a slow desk means
# the action does not run.
GUARD_TIMEOUT_S = 30
# Session calls carry the owner's own 120 s receipt budget; board tools at the desk may wait on a
# busy board.
CALL_TIMEOUT_S = 150
TOOL_TIMEOUT_S = 600


def jsonable(value):
    """What survives the JSON pipe: anything else becomes its string."""
    import json
    return json.loads(json.dumps(value, default=str))


class Peer:
    """One end of the desk pipe: request/reply calls both ways over the managed worker's frames.

    A read thread owns the input stream. ``reply`` frames go to the waiting caller, ``call`` frames run
    ``on_call`` on a pool thread and are answered, everything else goes to ``on_frame``. When the pipe
    closes or breaks every waiting caller gets :class:`DeskLinkLost` and ``on_lost`` runs once.
    """

    def __init__(self, reader, send, *, on_call=None, on_frame=None, on_lost=None, workers=8):
        import itertools
        import threading
        import time
        from concurrent.futures import ThreadPoolExecutor
        self._reader, self._send, self._on_call = reader, send, on_call
        self._on_frame, self._on_lost = on_frame, on_lost
        self._ids, self._lock = itertools.count(1), threading.Lock()
        self._waiting = {}
        self._clock = time.monotonic
        self.last_seen = self._clock()
        self.lost = threading.Event()
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix='desk-call')
        self._thread = threading.Thread(target=self._read, name='desk-peer-reader', daemon=True)

    def start(self):
        self._thread.start()

    def send(self, frame):
        self._send(frame)

    def call(self, op, *, timeout=CALL_TIMEOUT_S, **fields):
        """Ask the other end and wait; DeskLinkLost on a lost link or no answer, RuntimeError on its error."""
        import queue
        box, call_id = queue.SimpleQueue(), next(self._ids)
        with self._lock:
            if self.lost.is_set():
                raise DeskLinkLost('desk link lost')
            self._waiting[call_id] = box
        try:
            self._send({'type': 'call', 'id': call_id, 'op': op, **fields})
            try:
                reply = box.get(timeout=timeout)
            except queue.Empty:
                raise DeskLinkLost(f'no answer to {op}') from None
        except OSError as exc:
            raise DeskLinkLost('desk link lost') from exc
        finally:
            with self._lock:
                self._waiting.pop(call_id, None)
        if reply is None:
            raise DeskLinkLost('desk link lost')
        if 'error' in reply:
            raise RuntimeError(str(reply['error'])[:500])
        return reply.get('result')

    def _answer(self, frame):
        try:
            assert self._on_call is not None
            reply = {'type': 'reply', 'id': frame['id'], 'result': jsonable(self._on_call(frame))}
        except Exception as exc:  # health: allow BLE001 -- the caller gets the failure as its reply
            reply = {'type': 'reply', 'id': frame['id'], 'error': f'{type(exc).__name__}: {exc}'[:500]}
        try:
            self._send(reply)
        except (OSError, ValueError):
            pass  # the link is gone; the reader reports it

    def _read(self):
        from agent.managed_worker import read_frame
        try:
            while True:
                frame = read_frame(self._reader)
                self.last_seen = self._clock()
                kind = frame.get('type')
                if kind == 'reply' and type(frame.get('id')) is int:
                    with self._lock:
                        box = self._waiting.get(frame['id'])
                    if box is not None:
                        box.put(frame)
                elif kind == 'call' and type(frame.get('id')) is int and self._on_call is not None:
                    self._pool.submit(self._answer, frame)
                elif self._on_frame is not None:
                    self._on_frame(frame)
        except (EOFError, ValueError, OSError, RecursionError):
            pass
        finally:
            with self._lock:
                self.lost.set()
                for box in self._waiting.values():
                    box.put(None)
            if self._on_lost is not None:
                self._on_lost()
