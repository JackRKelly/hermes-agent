"""Opt-in SSH placement shared by the submitter and its fresh managed worker."""
import json
import os
import re
import subprocess
import time
from contextlib import suppress
from pathlib import Path

from hermes_cli import kanban_db as kb
from hermes_cli.config_effective import load_user_config_effective
from hermes_cli.kanban_db_connect import connect_closing
from hermes_constants import get_default_hermes_root


def _config():
    root = load_user_config_effective(get_default_hermes_root() / 'config.yaml', fail_closed=True)
    return root.get('kanban', {}).get('remote_commands', {})


def _prepare(cfg, machine, task, run, deadline):
    try:
        result = subprocess.run([os.path.expanduser(cfg['prepare']), '--task', task, '--run', str(run),
                                 '--machine', json.dumps(machine)], capture_output=True, text=True, check=False,
                                timeout=deadline - time.monotonic(), stdin=subprocess.DEVNULL,
                                env={k: v for k, v in os.environ.items() if k not in ('GH_TOKEN', 'LC_HERMES_GH_TOKEN', cfg['github_token_env'])})
        # The helper contract is non-secret; refuse even an accidental echo of the configured credential.
        secret = os.environ.get(cfg['github_token_env'])
        if secret and (secret in result.stdout or secret in (result.stderr or '')):
            raise ValueError('unexpected credential')
        if result.returncode:
            reason = result.stderr.strip().splitlines()[0][:240] if result.returncode == 3 else 'prepare failed'
            return {'machine': None, 'reason': reason}
        data = json.loads(result.stdout)
        cwd, env = data['cwd'], data['env']
        if not isinstance(cwd, str) or not cwd.startswith('/') or '\0' in cwd or not all(
                re.fullmatch('[A-Za-z_][A-Za-z_0-9]*', k) and k not in ('GH_TOKEN', 'LC_HERMES_GH_TOKEN', cfg['github_token_env'])
                and isinstance(v, str) and '\0' not in v for k, v in env.items()):
            raise ValueError('invalid preparation')
        # Worker config reads see only the frozen profile. Carry the root setting's name, never its value.
        return dict(machine=machine['name'], host=machine['host'], user=machine['user'], cwd=cwd, env=env,
                    github_token_env=cfg['github_token_env'])
    except subprocess.TimeoutExpired:
        return {'machine': None, 'reason': 'prepare timed out'}
    except Exception:  # health: allow BLE001 -- any helper failure keeps the card on this Mac; the event records it
        return {'machine': None, 'reason': 'prepare failed'}


def prepare_run(params, db):
    """Reserve atomically, then release the board lock before running the helper. Placement is optional."""
    with suppress(Exception, SystemExit):
        cfg = _config()
        if cfg.get('enabled') is not True or not isinstance(cfg.get('profiles'), list) or os.environ['HERMES_PROFILE'] not in cfg['profiles']:
            return
        deadline = time.monotonic() + float(cfg.get('prepare_timeout_seconds', 90))
        task, run = params['task_id'], params['run_id']
        with connect_closing(Path(db)) as conn:
            conn.execute('PRAGMA busy_timeout=50')
            with kb.write_txn(conn):
                if kb._latest_event(conn, task, 'remote_commands', run):
                    return
                used = dict(conn.execute("""SELECT json_extract(e.payload,'$.machine'), count(*) FROM task_runs r
                    JOIN task_events e ON e.id=(SELECT max(id) FROM task_events WHERE task_id=r.task_id
                        AND run_id=r.id AND kind='remote_commands') WHERE r.status='running' GROUP BY 1"""))
                machine = next((m for m in cfg['machines'] if m.get('enabled', True) is True and m.get('host') and m.get('user')
                                and used.get(m['name'], 0) < m['max_running']), None)
                reservation = {'machine': machine['name']} if machine else {'machine': None, 'reason': 'no free place'}
                kb._append_event(conn, task, 'remote_commands', reservation, run_id=run)
            if machine:
                placement = _prepare(cfg, machine, task, run, deadline)
                with kb.write_txn(conn):
                    kb._append_event(conn, task, 'remote_commands', placement, run_id=run)


def bind_remote(conn, context, policy):
    """Only a finished placement for this attempt can override its terminal."""
    task, run = context['task_id'], context['run_id']
    try:
        row = kb._latest_event(conn, task, 'remote_commands', run)
        if not row:
            return
        remote = json.loads(row[0])
        if remote['machine'] is None:
            return
        terminal = json.loads(policy['terminal_json'])
        terminal.update(TERMINAL_ENV='ssh', TERMINAL_SSH_HOST=remote['host'], TERMINAL_SSH_USER=remote['user'],
                        TERMINAL_CWD=remote['cwd'], TERMINAL_SSH_SYNC_FILES='false',
                        TERMINAL_SSH_EXPORTS=json.dumps(remote['env']), TERMINAL_SSH_TOKEN_NAME=remote['github_token_env'])
        policy['terminal_json'] = json.dumps(terminal)
    except Exception as exc:  # health: allow BLE001 -- only fall back if the board records it
        # The latest placement also controls slot accounting and workspace copy-back.
        reason = f'missing {exc.args[0]}' if isinstance(exc, KeyError) else type(exc).__name__
        with kb.write_txn(conn):
            kb._append_event(conn, task, 'remote_commands', {'machine': None, 'reason': f'local: bind failed ({reason})'}, run_id=run)
