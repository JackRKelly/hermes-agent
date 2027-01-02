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

# The only secret names a run may send, and only through the SSH pipe.
SECRET_NAMES = ('CLAUDE_CODE_OAUTH_TOKEN',)
# Profile-private setting whose value becomes CLAUDE_CODE_OAUTH_TOKEN in the Claude process only.
CLAUDE_TOKEN_SETTING = 'HERMES_REMOTE_CLAUDE_TOKEN'


class DeskLinkLost(RuntimeError):
    """The pipe to the desk closed or went silent: nothing may run on a guess."""


def tool_route(name):
    """``'remote'``, ``'desk'`` or None (refused). An allow-list: a tool on no list never runs."""
    if name in REMOTE_TOOLS:
        return 'remote'
    if name in DESK_TOOLS or (isinstance(name, str) and name.startswith(DESK_TOOL_PREFIXES)):
        return 'desk'
    return None


def refusal(name):
    return (f"Tool '{name}' is not available in this run: the agent runs on another machine and only the "
            f"terminal, file, code and vision tools plus the board, memory and skill tools are offered.")


_SECRET_KEY = re.compile(r'(token|secret|passw|api[_-]?key|credential|private[_-]?key|auth|bearer)', re.I)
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
