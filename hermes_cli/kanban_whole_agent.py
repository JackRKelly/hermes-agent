"""Whole agent on the other machine: the switch, the ready check, the count and the restart fence.

Off unless a ``kanban.remote_commands.machines`` entry carries ``whole_agents: {<profile>: n}`` with
n > 0. It is read at every start, so turning it off needs no restart and running cards finish.
"""
import json
import logging
import os
import subprocess
import threading
import time
from pathlib import Path

from agent.desk_protocol import FENCE_S
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect_closing
from hermes_constants import get_default_hermes_root

logger = logging.getLogger(__name__)

# The ready helper answers fast or the card runs today's way.
CHECK_TIMEOUT_S = 10
_SLOT_LOCK = threading.Lock()


def _limit(machine, profile):
    limits = machine.get('whole_agents')
    n = limits.get(profile, 0) if isinstance(limits, dict) else 0
    return n if type(n) is int and n > 0 else 0


def _running_whole_agents(conn, machine, profile):
    """Running attempts of *profile* whose latest placement receipt says the agent is there."""
    return conn.execute("""SELECT count(*) FROM task_runs r JOIN task_events e ON e.id=(SELECT max(id) FROM task_events
            WHERE task_id=r.task_id AND run_id=r.id AND kind='remote_commands') WHERE r.status='running' AND r.profile=?
            AND json_extract(e.payload,'$.machine')=? AND json_extract(e.payload,'$.agent')='there'""",
                        (profile, machine)).fetchone()[0]


def _count_all_boards(context, machine, profile):
    from hermes_cli import kanban_db_dispatch as dispatch
    with connect_closing(Path(context['db'])) as conn:
        own = _running_whole_agents(conn, machine, profile)
    return own + dispatch.count_running_tasks_other_boards(
        context.get('board'), count=lambda other: _running_whole_agents(other, machine, profile))


def _ready(helper, machine, profile):
    """``(descriptor, None)`` when the helper says go, else ``(None, reason)``."""
    if not isinstance(helper, str) or not helper.strip():
        return None, 'no agent_ready helper'
    try:
        done = subprocess.run([os.path.expanduser(helper), 'check', '--machine', machine, '--profile', profile],
                              capture_output=True, text=True, check=False, timeout=CHECK_TIMEOUT_S,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return None, 'agent_ready timed out'
    except (OSError, UnicodeError, ValueError):
        return None, 'agent_ready could not run'
    if done.returncode:
        return None, f'agent_ready refused ({done.returncode})'
    try:
        data = json.loads(done.stdout)
        if data['ok'] is not True or not all(isinstance(data[k], str) and data[k].startswith('/') and '\0' not in data[k]
                                             for k in ('python', 'repo', 'home')):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        return None, 'agent_ready gave no go'
    return {k: data[k] for k in ('python', 'repo', 'home')}, None


def _record(context, receipt, extra):
    """Append the placement receipt again with the agent decision; the latest event wins everywhere."""
    with connect_closing(Path(context['db'])) as conn, kb.write_txn(conn):
        if conn.execute('SELECT 1 FROM tasks WHERE id=? AND current_run_id=?',
                        (context['task_id'], context['run_id'])).fetchone():
            kb._append_event(conn, context['task_id'], 'remote_commands', {**receipt, **extra}, run_id=context['run_id'])


def whole_agent_plan(policy):
    """Decide, at the gateway's spawn, whether this placed card's agent runs there.

    Returns the desk descriptor (machine, host, user, cwd and the helper's python/repo/home) or
    None for today's way (agent here, commands there). A desk reservation must not fall back:
    the submitter may have admitted it above the main machine's cap.
    """
    context = json.loads(policy.kanban_json or 'null')
    if not context:
        return None
    with connect_closing(Path(context['db'])) as conn:
        row = kb._latest_event(conn, context['task_id'], 'remote_commands', context['run_id'])
    receipt = json.loads(row[0]) if row else {}
    if receipt.get('commands_at_desk') is True:
        return dict(receipt, cwd=receipt['repo'])
    try:
        from hermes_cli.kanban_remote_commands import _config
        cfg = _config()
        machine = next((m for m in cfg.get('machines', []) if m.get('name') == receipt.get('machine')), None)
        profile = context['profile']
        if not machine or 'cwd' not in receipt or receipt.get('agent') or not _limit(machine, profile):
            return None
        # One gateway process starts every run, so this lock makes count-then-record one step: two
        # cards starting together cannot both take the last slot.
        with _SLOT_LOCK:
            if _count_all_boards(context, machine['name'], profile) >= _limit(machine, profile):
                ready, reason = None, 'whole agents full'
            else:
                ready, reason = _ready(cfg.get('agent_ready'), machine['name'], profile)
            if ready is None:
                _record(context, receipt, {'agent_reason': reason})
                return None
            _record(context, receipt, {'agent': 'there'})
        return {**ready, **{k: receipt[k] for k in ('machine', 'host', 'user', 'cwd')}}
    except Exception:  # health: allow BLE001 -- the way that works today is the only fallback
        logger.exception('whole agent plan failed; running today\'s way')
        return None


def fence_path(task_id):
    return get_default_hermes_root() / 'whole-agent-fences' / f'{task_id}.json'


def write_fence(task_id, run_id, machine, *, gone=False):
    """Record the desk's last sign for this card's remote worker (or that it is confirmed gone)."""
    from utils import atomic_json_write
    path = fence_path(task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json_write(path, {'run_id': run_id, 'machine': machine, 'last_sign': time.time(), 'gone': gone})


def fence_reason(task_id):
    """Why this card may not start yet: its last remote worker is neither confirmed gone nor 7 minutes old."""
    try:
        data = json.loads(fence_path(task_id).read_text())
        if data.get('gone') is True or time.time() - float(data['last_sign']) >= FENCE_S:
            return None
        return f"previous remote agent on {data.get('machine')} not confirmed gone"
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        return 'cannot read the remote agent fence'  # fail closed: two writers are worse than a wait


async def worker_argv(policy, argv):
    """The command the gateway starts for this attempt: the desk when the agent goes there, else *argv*.

    A card whose last remote worker is not confirmed gone waits here, at most until the fence ends on
    its own, so the old and the new worker are never both alive (decision 13).
    """
    import asyncio
    import sys
    if not getattr(policy, 'kanban_json', None):
        return argv
    context = json.loads(policy.kanban_json)
    deadline = time.monotonic() + FENCE_S + 5
    while (reason := fence_reason(context['task_id'])) is not None:
        if time.monotonic() > deadline:
            raise RuntimeError(reason)
        await asyncio.sleep(2)
    plan = await asyncio.to_thread(whole_agent_plan, policy)
    if plan is None:
        return argv
    from agent.desk_protocol import strip_secrets
    return [sys.executable, '-m', 'agent.desk_worker', '--plan', json.dumps(strip_secrets(plan))]
