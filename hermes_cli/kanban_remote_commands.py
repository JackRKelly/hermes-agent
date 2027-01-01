"""Opt-in SSH placement shared by the submitter and its fresh managed worker."""
import json
import os
import re
import sqlite3
import subprocess
import time
from pathlib import Path

from hermes_cli import kanban_db as kb
from hermes_cli.config_effective import load_user_config_effective
from hermes_cli.kanban_db_connect import connect_closing
from hermes_constants import get_default_hermes_root


def _config():
    root = load_user_config_effective(get_default_hermes_root() / 'config.yaml', fail_closed=True)
    return root.get('kanban', {}).get('remote_commands', {})


def _prepare(cfg, machine, task, run, deadline, flags):
    try:
        result = subprocess.run([os.path.expanduser(cfg['prepare']), '--task', task, '--run', str(run),
                                 '--machine', json.dumps(machine), *flags], capture_output=True, text=True, check=False,
                                timeout=deadline - time.monotonic(), stdin=subprocess.DEVNULL,
                                env={k: v for k, v in os.environ.items() if k not in ('GH_TOKEN', 'LC_HERMES_GH_TOKEN', cfg['github_token_env'])})
        # The helper contract is non-secret; refuse even an accidental echo of the configured credential.
        secret = os.environ.get(cfg['github_token_env'])
        if secret and (secret in result.stdout or secret in (result.stderr or '')):
            raise ValueError('unexpected credential')
        if result.returncode == 3:
            return {'machine': None, 'reason': ((result.stderr or '').strip() or 'local').splitlines()[0][:240]}
        if result.returncode or '--no-place' in flags:
            raise ValueError('prepare failed')
        data = json.loads(result.stdout)
        cwd, env = data['cwd'], data['env']
        if not isinstance(cwd, str) or not cwd.startswith('/') or '\0' in cwd or not all(
                re.fullmatch('[A-Za-z_][A-Za-z_0-9]*', k) and k not in ('GH_TOKEN', 'LC_HERMES_GH_TOKEN', cfg['github_token_env'])
                and isinstance(v, str) and '\0' not in v for k, v in env.items()):
            raise ValueError('invalid preparation')
        # Worker config reads see only the frozen profile. Carry the root setting's name, never its value.
        return dict(machine=machine['name'], host=machine['host'], user=machine['user'], cwd=cwd, env=env,
                    github_token_env=cfg['github_token_env'], **({'keeps_work': True} if flags or data.get('keeps_work') is True else {}))
    except subprocess.TimeoutExpired:
        reason = 'prepare timed out'
    except Exception:  # health: allow BLE001 -- never put raw helper output or exceptions on the board
        reason = 'prepare failed'
    return {'machine': machine['name'], 'keeps_work': True, 'reason': reason} if flags else {'machine': None, 'reason': reason}


def _reserve(conn, cfg, task, run, previous):
    enabled = cfg.get('enabled') is True and isinstance(cfg.get('profiles'), list) and os.environ.get('HERMES_PROFILE') in cfg['profiles']
    returning = previous.get('keeps_work') is True
    if not enabled and not returning:
        return None, []
    with kb.write_txn(conn):
        # Recheck under the slot lock: concurrent submitters must not prepare twice.
        if kb._latest_event(conn, task, 'remote_commands', run):
            return None, None
        used = dict(conn.execute("""SELECT json_extract(e.payload,'$.machine'), count(*) FROM task_runs r
            JOIN task_events e ON e.id=(SELECT max(id) FROM task_events WHERE task_id=r.task_id
                AND run_id=r.id AND kind='remote_commands') WHERE r.status='running' GROUP BY 1"""))
        machines = [m for m in cfg['machines'] if not returning or m['name'] == previous['machine']]
        free = next((m for m in machines if enabled and m.get('enabled', True) is True and m.get('host') and m.get('user')
                     and used.get(m['name'], 0) < m['max_running']), None)
        flags = []
        machine = free
        if returning:
            # An interrupted reservation must still point the next attempt at the only copy.
            machine = machines[0]
            flags = ['--returning'] if free else ['--returning', '--no-place']
        reservation = {'machine': machine['name']} if machine else {'machine': None, 'reason': 'no free place'}
        if returning:
            reservation['keeps_work'] = True
        kb._append_event(conn, task, 'remote_commands', reservation, run_id=run)
        return machine, flags


def prepare_run(params, db):
    """False prevents admission until the helper confirms where retained work lives."""
    try:
        return _place(params, db)
    except sqlite3.OperationalError as exc:
        # Only a busy board is transient; a schema or I/O error must stay a counted crash.
        if exc.sqlite_errorcode not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
        # Unknown ownership isn't permission to start locally. Record a free reclaim.
        with connect_closing(Path(db)) as conn:
            return _stop(conn, params, 'cannot read remote work location')


def _stop(conn, params, reason):
    with kb.write_txn(conn):
        kb._append_event(conn, params['task_id'], 'worker_stopped',
                         dict(claim_lock=params['claim_lock'], cause=reason), run_id=params['run_id'])
    return False


def _place(params, db):
    task, run = params['task_id'], params['run_id']
    with connect_closing(Path(db)) as conn:
        # Reviews share the card, not the builder's worktree or its restoration receipt.
        row = conn.execute("""SELECT e.payload, e.run_id FROM task_events e JOIN task_runs r ON r.id=e.run_id
            WHERE e.task_id=? AND e.kind='remote_commands' AND r.profile=(SELECT profile FROM task_runs WHERE id=?)
            ORDER BY e.id DESC LIMIT 1""", (task, run)).fetchone()
        previous = json.loads(row[0]) if row else {}
        if row and row[1] == run:
            return not previous.get('keeps_work') or 'cwd' in previous
        try:
            if not previous.get('keeps_work'):
                conn.execute('PRAGMA busy_timeout=50')
            cfg = _config()
            deadline = time.monotonic() + float(cfg.get('prepare_timeout_seconds', 90))
            machine, flags = _reserve(conn, cfg, task, run, previous)
            if not machine:
                return flags is not None
            placement = _prepare(cfg, machine, task, run, deadline, flags)
            with kb.write_txn(conn):
                # A slow helper must never overwrite the next attempt's work location.
                if not conn.execute('SELECT 1 FROM tasks WHERE id=? AND current_run_id=?', (task, run)).fetchone():
                    return False
                kb._append_event(conn, task, 'remote_commands', placement, run_id=run)
            if not placement.get('keeps_work') or 'cwd' in placement:
                return True
            reason = placement['reason']
        except (Exception, SystemExit):  # health: allow BLE001 -- placement is optional only before remote work exists
            if not previous.get('keeps_work'):
                return True
            reason = 'cannot prepare retained remote work'
        return _stop(conn, params, reason)


def bind_remote(conn, context, policy):
    """Only a finished placement for this attempt can override its terminal."""
    task, run = context['task_id'], context['run_id']
    row = kb._latest_event(conn, task, 'remote_commands', run)
    if not row:
        return
    remote = json.loads(row[0])
    try:
        if remote['machine'] is None:
            return
        terminal = json.loads(policy['terminal_json'])
        terminal.update(TERMINAL_ENV='ssh', TERMINAL_SSH_HOST=remote['host'], TERMINAL_SSH_USER=remote['user'],
                        TERMINAL_CWD=remote['cwd'], TERMINAL_SSH_SYNC_FILES='false', TERMINAL_SSH_RUN=f'{task}:{run}',
                        TERMINAL_SSH_EXPORTS=json.dumps(remote['env']), TERMINAL_SSH_TOKEN_NAME=remote['github_token_env'])
        policy['terminal_json'] = json.dumps(terminal)
    except Exception as exc:  # health: allow BLE001 -- only fall back if the board records it
        if remote.get('keeps_work'):
            raise
        # The latest placement also controls slot accounting and workspace copy-back.
        reason = f'missing {exc.args[0]}' if isinstance(exc, KeyError) else type(exc).__name__
        with kb.write_txn(conn):
            kb._append_event(conn, task, 'remote_commands', {'machine': None, 'reason': f'local: bind failed ({reason})'}, run_id=run)


def _reachable(terminal):
    # Probe independently: a dead multiplexed connection may still be hanging on a command.
    target = f"{terminal['TERMINAL_SSH_USER']}@{terminal['TERMINAL_SSH_HOST']}"
    cmd = ['ssh', '-oControlPath=none', '-oBatchMode=yes', '-oConnectTimeout=10']
    if terminal.get('TERMINAL_SSH_KEY'):
        cmd.extend(['-i', terminal['TERMINAL_SSH_KEY']])
    if terminal.get('TERMINAL_SSH_PORT', '22') != '22':
        cmd.extend(['-p', str(terminal['TERMINAL_SSH_PORT'])])
    try:
        return subprocess.run([*cmd, target, 'true'],
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _watch(policy, controls, done, clock=time.monotonic, interval=15):
    from gateway.session_kanban import record_worker_stopped
    terminal = json.loads(policy.terminal_json)
    lost = None
    while not done.wait(interval):
        now = clock()
        if _reachable(terminal):
            lost = None
        elif lost is None:
            lost = now
        elif now - lost >= 300 and not done.is_set():
            record_worker_stopped(policy, 'Remote commands unreachable for five minutes', pid=os.getpid())
            controls.stop()
            return


def watch_placement(policy, controls):
    """Cover long commands and idle turns, not just the time between terminal calls."""
    if json.loads(policy.terminal_json).get('TERMINAL_SSH_RUN'):
        from agent.memory_provider import spawn_context_thread
        from gateway.session_kanban import _TURNS_DONE
        spawn_context_thread(_watch, name='kanban-ssh-watch', args=(policy, controls, _TURNS_DONE)).start()
