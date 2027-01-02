"""Board-local admission control. Only the read under the claim's write lock is authoritative."""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from pathlib import Path

_log = logging.getLogger(__name__)

# Expire picks on the transition, not on a later read: a reopened task needs a new pick.
SCHEMA = """
CREATE TABLE IF NOT EXISTS board_pause (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), since INTEGER NOT NULL, actor TEXT NOT NULL,
    reason TEXT, intake TEXT NOT NULL, replies TEXT NOT NULL, picked TEXT NOT NULL DEFAULT '[]'
);
CREATE TRIGGER IF NOT EXISTS expire_pause_pick AFTER UPDATE OF status ON tasks
WHEN NEW.status IN ('done','archived') AND EXISTS (SELECT 1 FROM board_pause)
BEGIN
    UPDATE board_pause SET picked=(SELECT json_group_array(value) FROM json_each(picked) WHERE value != NEW.id);
END;
"""


@dataclass(frozen=True)
class Pause:
    """The single persisted pause; switches are also the CLI wire values."""
    since: int
    by: str
    reason: str | None
    intake: str
    replies: str
    picked: tuple[str, ...]


def read(conn) -> Pause | None:
    """Read the current transaction's state, never a process cache."""
    try:
        row = conn.execute('SELECT since,actor,reason,intake,replies,picked FROM board_pause').fetchone()
    except sqlite3.OperationalError as exc:  # a board opened before this table existed was never paused
        if 'no such table' not in str(exc):
            raise
        return None
    return Pause(*row[:5], tuple(json.loads(row[5]))) if row else None


def _reply(conn, tid):
    from hermes_cli.kanban_approved_send_lane import approved_send
    from hermes_cli.kanban_db_dispatch_caps import OUTSIDE_FLEET
    from hermes_cli.kanban_reply_lane import conversation

    row = conn.execute(f'SELECT t.* FROM tasks t WHERE t.id=? AND {OUTSIDE_FLEET}', (tid,)).fetchone()
    return bool(row and conversation(row)) or approved_send(conn, {'id': tid})


def allowed(conn, tid):
    """Check before even parent demotion, route changes or a reply wake."""
    state = read(conn)
    return not state or tid in state.picked or (state.replies == 'on' and _reply(conn, tid))


def fast_settings(state, settings):
    """No bypass for picks: keep only the two explicit reply routes."""
    if not state or not settings:
        return settings
    if state.replies == 'off':
        return None
    return replace(settings, reply_only=True, urgent=0, support=None)


def candidates(conn, rows, state):
    """Filter before default assignment, reservation and provider probes."""
    if not state:
        return rows
    ids = set(state.picked)
    if state.replies == 'on':
        from hermes_cli.kanban_approved_send_lane import eligible_rows
        from hermes_cli.kanban_db_dispatch_caps import OUTSIDE_FLEET
        from hermes_cli.kanban_reply_lane import conversation
        ids.update(r['id'] for r in eligible_rows(conn))
        trusted = conn.execute(f"SELECT t.* FROM tasks t WHERE status IN ('ready','review') AND {OUTSIDE_FLEET}")
        ids.update(r['id'] for r in trusted if conversation(r))
    return [r for r in rows if r['id'] in ids]


def spawn_lock(conn):
    """Serialize stop with the final run check through PID publication, never workspace setup.

    Don't hold SQLite's writer lock across process creation: workers may bind themselves.
    """
    from hermes_cli.auth import _file_lock
    from hermes_cli.kanban_db_connect import _main_db_file
    path = _main_db_file(conn)
    if not path:
        return nullcontext()
    return _file_lock(Path(path + '.spawn.lock'), threading.local(), 30, 'Kanban spawn still in progress')


@contextmanager
def spawn_fence(conn, task):
    """Yield True while ``task``'s claim is still its live run, holding the stop lock until the
    caller has published the worker PID, so a stop cannot reclaim a card between the check and the spawn."""
    with spawn_lock(conn):
        row = conn.execute('SELECT status,current_run_id,claim_lock FROM tasks WHERE id=?', (task.id,)).fetchone()
        yield bool(row and tuple(row) == ('running', task.current_run_id, task.claim_lock))


def _stop(conn):
    from hermes_cli import kanban_db as kb
    with spawn_lock(conn):
        for (tid,) in conn.execute("SELECT id FROM tasks WHERE status='running'").fetchall():
            if not allowed(conn, tid) and kb.reclaim_task(conn, tid, reason='board pause'):
                print(f'Stopped {tid}')


def _pick(conn, tid, state: Pause):
    from hermes_cli import kanban_db as kb
    task = kb.get_task(conn, tid)
    if not task:
        return 'not found'
    if state.replies == 'on' and _reply(conn, tid):  # the reply lane starts it past the limits; a pick would not
        return 'already allowed as a reply card (--keep-replies)'
    if task.status == 'blocked':
        return 'blocked: an approval or question is open'
    if task.status in ('done', 'archived', 'triage', 'running'):
        return 'already running' if task.status == 'running' else task.status
    parents = kb.unsatisfied_parents(conn, tid)
    if parents:
        return 'open parents: ' + ', '.join(pid for pid, _ in parents)
    if not task.assignee:
        return 'no assignee'
    if task.status == 'scheduled':
        if not kb.unblock_task(conn, tid, reason='picked while paused'):
            return 'could not wake'
    elif task.status not in ('ready', 'review'):
        return task.status
    return None


def _hold(conn, tid):
    from hermes_cli import kanban_caps as caps, kanban_db as kb, kanban_db_dispatch as dispatcher
    from hermes_cli import kanban_db_dispatch_caps as limits, kanban_disk_guard as disk
    from hermes_cli.kanban_db_health import read_snapshot
    config = caps.dispatcher_dispatch_config()
    if not config.caps:
        return 'limits unavailable'
    result = dispatcher.DispatchResult()
    task = kb.get_task(conn, tid)
    if not task or task.status not in ('ready', 'review'):
        return None
    snapshot = disk.begin_tick(conn, disk.parse_disk_guard(config.section.get('disk_guard')), dry_run=True)
    if disk.hold_card(conn, tid, task.assignee, result, snapshot, dry_run=True):
        return 'disk pressure'
    may_start, _ = limits.tick_spawn_budget(conn, result, max_spawn=config.section.get('max_spawn'),
                                           max_in_progress=config.effective_total, board=kb.get_current_board())
    if not may_start:
        return {'host': 'total limit', 'max_spawn': 'board limit', 'memory': 'memory pressure'}.get(result.held_limit)
    policy = caps.ProfileCapPolicy.build(config.caps.per_profile, dict(config.caps.by_profile))
    limit, counts = limits.per_profile_state(conn, policy)
    if limits.lane_held(conn, tid, task.assignee, result, task.status, True, limit, counts, snapshot):
        if result.skipped_per_profile_capped:
            return 'profile limit'
        return result.respawn_guarded[0][1] if result.respawn_guarded else 'provider hold'
    # CPU is a rolling sample owned by the gateway, not measurable in one CLI call.
    last = read_snapshot(kb.kanban_db_path()) or {}
    if last.get('dispatch', {}).get('held_back', {}).get('cpu_pressure'):
        return 'CPU pressure on the last tick'
    return None


def _start(conn, ids):
    from hermes_cli import kanban_db as kb
    not_paused = 'Not paused. The queue starts each card in turn; hermes kanban urgent moves it ahead.'
    initial = read(conn)
    if not initial:
        print(not_paused)
        return 0
    # Checks and wakes run outside the pick transaction: unblock_task opens its own write transaction.
    outcomes = {tid: _pick(conn, tid, initial) for tid in dict.fromkeys(ids)}
    with kb.write_txn(conn):
        state = read(conn)
        if not state:  # resumed while we checked: the cards simply run in their turn
            print(not_paused)
            return 0
        picks = dict.fromkeys(state.picked)
        picks.update(dict.fromkeys(tid for tid, error in outcomes.items() if not error))
        conn.execute('UPDATE board_pause SET picked=?', (json.dumps(list(picks)),))
    for tid, error in outcomes.items():
        hold = None if error else _hold(conn, tid)
        print(f'{tid}:', error or (f'picked; waiting for {hold}' if hold else 'picked for the next available slot'))
    return int(any(outcomes.values()))


def _job_id(value):
    # Cron generates 12-character IDs. YAML 1.1 reads 0 + 11 octal digits
    # as an integer smaller than any 12-digit decimal. Restore the lost zeros.
    if type(value) is int and 0 <= value < 8**11:
        return f'{value:012o}'
    return str(value)


def _job_sets(state):
    from hermes_cli.config_effective import load_user_config_effective
    from hermes_constants import get_default_hermes_root
    config = load_user_config_effective(get_default_hermes_root() / 'config.yaml') or {}
    pause = (config.get('kanban') or {}).get('pause') or {}
    intake, replies = ({_job_id(v) for v in pause.get(key) or []} for key in ('intake_jobs', 'reply_jobs'))
    all_jobs = intake | replies
    if not state or state.intake == 'on':
        return all_jobs, set()
    return all_jobs, intake if state.replies == 'on' else all_jobs


def _existing(board=None):
    from hermes_cli import kanban_db as kb
    path = kb.kanban_db_path(board)
    if not path.is_file():
        return None
    return closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=0.25))


def paused(board):
    """Probe a board without initializing a missing database from the gateway."""
    db = _existing(board)
    if not db:
        return False
    with db as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='board_pause'").fetchone():
            return False
        return read(conn) is not None


def held_jobs():
    """Read before the due scan changes occurrences. A broken board must not disable cron."""
    from hermes_cli.config_backend import ConfigBackendUnavailable
    try:
        db = _existing()
        if db:
            with db as conn:
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name='board_pause'").fetchone():
                    state = read(conn)
                    if state and state.intake == 'off':
                        return _job_sets(state)[1]
    except (Exception, ConfigBackendUnavailable):  # health: allow BLE001 -- optional board gate fails open for cron
        _log.warning('Cannot read Kanban intake pause; running cron normally', exc_info=True)
    return set()


def _jobs(state):
    from cron import jobs
    from hermes_cli.profiles import profiles_to_serve
    listed, held = _job_sets(state)
    result = {'jobs_held': [], 'jobs_off': []}
    if not listed:
        return result
    for profile, home in profiles_to_serve(True, include_standalone=True, include_parked=True):
        if not (home / 'cron' / 'jobs.json').is_file():
            continue
        with jobs.use_cron_store(home):
            for job in jobs.load_jobs():
                jid = job.get('id')
                if jid not in listed:
                    continue
                info = {'id': jid, 'name': job.get('name') or jid, 'profile': profile}
                if not job.get('enabled', True) or jobs._has_pause_marker(job) or jobs.is_terminal_job(job):
                    result['jobs_off'].append(info)
                elif jid in held:
                    result['jobs_held'].append(info)
    return result


def status(conn, state):
    """Board summary shared by health and the operator sign; no cron store scans."""
    counts = dict(conn.execute("SELECT status,count(*) FROM tasks WHERE status IN ('running','ready','review') GROUP BY status"))
    fields = asdict(state) if state else dict(since=None, by=None, reason=None, intake='on', replies='on', picked=[])
    return dict(fields, paused=bool(state), waiting=counts.get('ready', 0) + counts.get('review', 0),
                running=counts.get('running', 0))


def summary(conn):
    """The `status` dict while paused, else None (the health snapshot's `paused` key)."""
    state = read(conn)
    return status(conn, state) if state else None


def _line(info):
    if not info['paused']:
        return 'Not paused.'
    since = time.strftime('%I:%M %p', time.localtime(info['since'])).lstrip('0')
    reason = ': ' + ' '.join(info['reason'].split()) if info['reason'] else ''
    replies = 'on' if info['replies'] == 'on' else 'paused'
    return (f"PAUSED since {since} by {info['by']}{reason}. Intake {info['intake']}, replies {replies}, "
            f"{len(info['picked'])} picked, {info['waiting']} waiting.")


def print_sign():
    """General status must also work without Kanban or before the first migration."""
    try:
        db = _existing()
        if db:
            with db as conn:
                if state := read(conn):
                    print(_line(status(conn, state)))
    except (OSError, sqlite3.Error, ValueError):
        _log.debug('Kanban sign unavailable', exc_info=True)


def command(args):
    """Handle CLI and slash controls with the same worker fence and board resolution."""
    from agent.delegation_context import is_delegated_child_process_context
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
    from hermes_cli.kanban import _profile_author
    action = args.kanban_action
    query = action == 'pause' and args.status
    previous = None
    if not query and (os.environ.get('HERMES_KANBAN_TASK') or is_delegated_child_process_context()):
        raise PermissionError(f'{action} is orchestrator-only; not available to a card worker or delegated child')
    with kbc.connect_closing() as conn:
        if action == 'start':
            return _start(conn, args.task_ids)
        if not query:
            with kb.write_txn(conn):
                if action == 'resume':
                    previous = read(conn)
                    conn.execute('DELETE FROM board_pause')
                else:
                    conn.execute('INSERT OR IGNORE INTO board_pause VALUES(1,?,?,NULL,\'on\',\'off\',\'[]\')',
                                 (int(time.time()), _profile_author()))
                    conn.execute('UPDATE board_pause SET reason=coalesce(?,reason), intake=coalesce(?,intake), '
                                 'replies=coalesce(?,replies)', (args.reason, args.intake, args.replies))
            if action == 'pause' and args.stop_running:
                _stop(conn)
        state = read(conn)
        info = status(conn, state)
        if query or action == 'resume':
            info.update(_jobs(state))
        if query and args.json:
            print(json.dumps(info))
        elif action == 'resume':
            intake = ' Intake jobs run again.' if previous and previous.intake == 'off' else ''
            print(f"Resumed. {info['waiting']} cards can start subject to limits.{intake}")
        else:
            print(_line(info))
        if not (query and args.json):
            for job in info.get('jobs_off', []):
                print(f"Still off: {job['name']} ({job['profile']})")
    return 0
