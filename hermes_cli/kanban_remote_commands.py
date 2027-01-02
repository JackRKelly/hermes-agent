"""Opt-in SSH placement shared by the submitter and its fresh managed worker."""
import hashlib
import json
import logging
from collections import Counter
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
import math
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


@dataclass(frozen=True)
class _Failure:
    # Machine health must not be inferred from a helper's free-form explanation.
    reason: str
    unavailable: bool = False
    skipped: bool = False
    retryable: bool = False


# Helper exit for a broken first-placement link (ssh 255). Exit 5 stays "machine unavailable" (disk,
# SSD budget, config), which an answering host must still pause for; never infer it from stderr.
CONNECTION_EXIT = 7
# Below this share a probe cannot finish, and a timeout would pause a host nobody asked.
_PROBE_FLOOR = 2


def _connection_failure(cfg, machine, deadline, reason):
    # Fresh work only: pause just when the host also fails a separate probe within this attempt's share.
    remaining = deadline - time.monotonic()
    target = dict(TERMINAL_SSH_USER=machine['user'], TERMINAL_SSH_HOST=machine['host'],
                  TERMINAL_SSH_EXCLUDE_TOKEN=cfg['github_token_env'])
    down = remaining >= _PROBE_FLOOR and not _reachable(target, timeout=min(5, remaining))
    return _Failure(reason, unavailable=down, retryable=True)


def _prepare(cfg, machine, task, run, deadline, flags):
    """Return a final receipt or a classified, credential-checked failure."""
    try:
        result = subprocess.run([os.path.expanduser(cfg['prepare']), '--task', task, '--run', str(run),
                                 '--machine', json.dumps(machine), *flags], capture_output=True, text=True, check=False,
                                timeout=deadline - time.monotonic(), stdin=subprocess.DEVNULL,
                                env={k: v for k, v in os.environ.items() if k not in ('GH_TOKEN', 'LC_HERMES_GH_TOKEN', cfg['github_token_env'])})
        # The helper contract is non-secret; refuse even an accidental echo of the configured credential.
        secret = os.environ.get(cfg['github_token_env'])
        exposed = secret and (secret in result.stdout or secret in (result.stderr or ''))
        if result.returncode in (5, CONNECTION_EXIT):
            reason = 'prepare failed' if exposed or flags else ((result.stderr or '').strip() or 'unavailable').splitlines()[0][:240]
            # Retained work stays pinned and keeps its pause on either exit.
            if result.returncode == 5 or flags:
                return _Failure(reason, unavailable=True, retryable=True)
            return _connection_failure(cfg, machine, deadline, reason)
        if exposed:
            if result.returncode == 3 and not flags:
                return {'machine': None, 'reason': 'prepare failed'}
            return _Failure('prepare failed')
        if result.returncode == 3:
            return {'machine': None, 'reason': ((result.stderr or '').strip() or 'local').splitlines()[0][:240]}

        if result.returncode == 6:
            return _Failure(((result.stderr or '').strip() or 'unsupported').splitlines()[0][:240], skipped=True)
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
                    github_token_env=cfg['github_token_env'], **_placement_options(data, flags))
    except subprocess.TimeoutExpired:
        # A slow checkout is not evidence that other cards cannot use this host.
        # The helper never answered, so this card may still have asked for no token.
        target = dict(TERMINAL_SSH_USER=machine['user'], TERMINAL_SSH_HOST=machine['host'],
                      TERMINAL_SSH_EXCLUDE_TOKEN=cfg['github_token_env'])
        down = not flags and not _reachable(target, timeout=5)
        return _Failure('prepare timed out', unavailable=down, retryable=True)
    except Exception:  # health: allow BLE001 -- never put raw helper output or exceptions on the board
        return _Failure('prepare failed')


def _placement_options(data, flags):
    options = {}
    if flags or data.get('keeps_work') is True:
        options['keeps_work'] = True
    if data.get('github_token') is False:
        options['github_token'] = False
    return options


def _previous(conn, task, profile):
    # Reviews share the card, not the builder's worktree or restoration receipt.
    row = conn.execute("""SELECT e.payload, e.run_id FROM task_events e JOIN task_runs r ON r.id=e.run_id
        WHERE e.task_id=? AND e.kind='remote_commands' AND r.profile=? ORDER BY e.id DESC LIMIT 1""",
                       (task, profile)).fetchone()
    return (json.loads(row[0]), row[1]) if row else ({}, None)


def _machines(cfg, previous, untried=None):
    if previous.get('keeps_work'):
        return [m for m in cfg['machines'] if m['name'] == previous['machine']]
    return [m for m in cfg['machines'] if untried is None or m['name'] in untried]


def _validate_profile_limits(machine):
    limits = machine.get('max_running_by_profile', {})
    if not isinstance(limits, dict) or any(
            not isinstance(p, str) or not p.strip() or type(n) is not int or n < 0 for p, n in limits.items()):
        raise ValueError('invalid max_running_by_profile')


def _free(machines, used, profile=None, by_profile=None):
    # Largest share of free places, so an empty one-place PC beats a busy eight-place Mac (by count
    # the PC would wait until the Mac had 7 used). A full machine is never a candidate, which also
    # keeps max_running 0 out of the division. max keeps config order on ties.
    # Count candidates to share the remaining time.
    def room(m):
        return m['max_running'] - used.get(m['name'], 0)

    def accepts(m):
        limit = m.get('max_running_by_profile', {}).get(profile)
        return limit is None or (by_profile is not None and by_profile[m['name'], profile] < limit)

    available = [m for m in machines if m.get('enabled', True) is True and m.get('host') and m.get('user')
                 and room(m) > 0 and accepts(m)]
    return max(available, key=lambda m: Fraction(room(m), m['max_running']), default=None), len(available)


@lru_cache(maxsize=1)
def _invalid_total():
    logging.getLogger(__name__).warning('Ignoring kanban.remote_commands.max_total: expected a positive integer')


class _Places:
    """One tick's estimate. Only the submitter makes a binding reservation."""

    def __init__(self, conn, cfg, board=None):
        self.conn, self.cfg = conn, cfg
        self.limit = cfg.get('max_total')
        if 'max_total' in cfg and (type(self.limit) is not int or self.limit < 1):
            _invalid_total()
            self.limit = None
        self.used, self.placed, self.remote = Counter(), Counter(), Counter()
        self.by_profile, self.placed_by_profile = Counter(), Counter()
        self.history, self.paused, self.success = {}, {}, {}
        self.waits, self.covered, self.loaded = {}, set(), False
        # Per card/profile: (event id, refused run was remote_only) of the last placement event.
        self.marks, self.changes, self.helper = {}, {}, None
        folders = cfg.get('workspaces')
        self.folders = None if folders is None else {os.path.normpath(os.path.expanduser(f)) for f in folders}
        # Scratch paths are assigned only after claim. Predict the parent without creating it.
        self.scratch_allowed = (self.folders is not None and
                                os.path.normpath(kb.workspaces_root(board=board)) in self.folders)
        # Set when a card waits or starts elsewhere: the only ticks worth a log line.
        self.noted = False
        self.total = self.main = 0
        self.path = conn.execute('PRAGMA database_list').fetchone()[2]
        self._read(conn)

    def _recent(self, conn):
        for stamp, payload in conn.execute("""SELECT created_at,payload FROM task_events
                WHERE kind='remote_commands' AND created_at>? ORDER BY created_at,id""", (int(time.time())-600,)):
            data = json.loads(payload)
            for name in data.get('unavailable', []):
                if self.success.get(name, 0) <= stamp:
                    self.paused[name] = max(self.paused.get(name, 0), stamp+600)
            name = data.get('machine')
            if name and data.get('cwd'):
                self.success[name] = max(self.success.get(name, 0), stamp)
                if self.paused.get(name, 0) <= stamp+600:
                    self.paused.pop(name, None)

    def _read(self, conn):
        # A caller can pass a named board connection without passing its slug.
        if conn is not self.conn and conn.execute('PRAGMA database_list').fetchone()[2] == self.path:
            return 0
        self._recent(conn)
        before = self.total
        pending = []
        for task, profile, payload, marked in conn.execute("""SELECT t.id,t.assignee,e.payload,
                (SELECT coalesce(payload,'{}') FROM task_events WHERE run_id=t.current_run_id AND kind='remote_only')
                FROM tasks t LEFT JOIN task_events e ON e.id=(SELECT max(id) FROM task_events
                WHERE run_id=t.current_run_id AND kind='remote_commands') WHERE t.status='running'"""):
            self.total += 1
            data = json.loads(payload) if payload else {}
            name = data.get('machine')
            if not payload:
                pending.append((task, profile, marked))
            # A reservation can fall back until a receipt arrives, unless marked.
            placed = marked or (name and data.get('cwd'))
            if name:
                self._count(name, profile, placed)
            if placed:
                if conn is self.conn and profile in self.cfg['profiles']:
                    self.remote[profile] += 1
            else:
                self.main += 1
        for task, profile, marked in pending:
            self.started(task, profile, bool(marked), conn, json.loads(marked) if marked else {})
        return self.total - before

    def _count(self, name, profile, placed):
        self.used[name] += 1
        self.by_profile[name, profile] += 1
        if placed:
            self.placed[name] += 1
            self.placed_by_profile[name, profile] += 1

    def line(self, cap):
        parts = [f'main Mac {self.main}/{cap or "-"}']
        for m in self.cfg['machines']:
            name = m['name']
            until = self.paused.get(name)
            pause = time.strftime(' paused until %H:%M:%S %Z', time.localtime(until)) if until else ''
            profiles = ', '.join(f"{p.removeprefix('crew-pilot-claude-')} {self.placed_by_profile[name, p]}/{limit}"
                                 for p, limit in m.get('max_running_by_profile', {}).items())
            detail = f' ({profiles})' if profiles else ''
            parts.append(f"{name} {self.placed[name]}/{m['max_running'] if m.get('enabled', True) else 0}{detail}{pause}")
        return ', '.join([*parts, f'total {self.total}/{self.limit or cap or "-"}'])

    def waiting(self, task, profile, dry_run):
        if profile not in self.cfg['profiles']:
            return False
        last, run = self._last(task, profile)
        if not last.get('keeps_work'):
            return False
        machines = _machines(self.cfg, last)
        if not machines or not machines[0].get('enabled', True) or self._choice(last, {}, profile)[0]:
            return False
        # Scope the clock to the attempt retaining work, not the lifetime of the card.
        self._load()
        wait = self.waits.get(run)
        if wait is not None:
            return time.time() - wait < 1800
        if not dry_run:
            with kb.write_txn(self.conn):
                kb._append_event(self.conn, task, 'remote_wait',
                                 {'reason': f"waiting for a place on {last['machine']}"}, run_id=run)
            self.waits[run] = time.time()
        return True

    def _load(self):
        """Batch placement history, covered card IDs, wait starts and changes in four queries.

        One query per card would make the tick's cost grow with the queue (it runs under the
        dispatch lock). Cards not covered fall back to `_previous`.
        """
        if self.loaded:
            return
        self.loaded = True
        marks = ','.join('?' * len(self.cfg['profiles']))
        ids = f"""(SELECT id FROM tasks WHERE status IN ('ready','review') AND assignee IN ({marks}))"""
        profiles = list(self.cfg['profiles'])
        raw = {}
        for task, profile, payload, run, event, marked in self.conn.execute(f"""SELECT e.task_id, r.profile,
                e.payload, e.run_id, e.id,
                EXISTS(SELECT 1 FROM task_events m WHERE m.run_id=e.run_id AND m.kind='remote_only')
                FROM task_events e JOIN task_runs r ON r.id=e.run_id
                WHERE e.kind='remote_commands' AND e.task_id IN {ids} ORDER BY e.id""", profiles):
            raw[task, profile] = payload, run
            self.marks[task, profile] = event, bool(marked)
        # Refused submitters spawn too, but only admitted workers bind. Work in any
        # profile can change what the next one needs (e.g. a new head for review).
        for task, event in self.conn.execute(f"""SELECT task_id, max(id) FROM task_events
                WHERE kind IN ('edited','worker_bound') AND task_id IN {ids} GROUP BY task_id""", profiles):
            self.changes[task] = event
        try:
            # Metadata-only installs must not restart every refused card.
            self.helper = hashlib.sha256(Path(self.cfg['prepare']).expanduser().read_bytes()).hexdigest()[:16]
        except OSError:
            self.helper = None
        self.covered = {r[0] for r in self.conn.execute(f'SELECT id FROM tasks WHERE id IN {ids}', profiles)}
        for (task, profile), (payload, run) in raw.items():
            self.history[task, profile] = json.loads(payload), run
        for run, stamp in self.conn.execute(f"""SELECT run_id, min(created_at) FROM task_events
                WHERE kind='remote_wait' AND task_id IN {ids} GROUP BY run_id""", profiles):
            self.waits[run] = stamp

    def _last(self, task, profile):
        key = task, profile
        self._load()
        if key not in self.history:
            # A covered card with no event has never been placed; only others need a query.
            self.history[key] = ({}, None) if task in self.covered else _previous(self.conn, task, profile)
        return self.history[key]

    def charge(self, task, profile, remote_only):
        """Count a start made this tick so later rows cannot reuse its place."""
        self.started(task, profile, remote_only)
        self.total += 1
        self.main += int(not remote_only)
        self.noted = self.noted or remote_only

    def eligible(self, row):
        """Check estimated room, including pending runs that have no placement yet."""
        if row['assignee'] not in self.cfg['profiles']:
            return False
        try:
            # Checked before the refusal so a card that can never be placed keeps its one try.
            if self.folders is not None:
                if row['workspace_path']:
                    if os.path.dirname(os.path.normpath(os.path.expanduser(row['workspace_path']))) not in self.folders:
                        return False
                elif row['workspace_kind'] != 'scratch' or not self.scratch_allowed:
                    return False
            last, _ = self._last(row['id'], row['assignee'])
            machine, _ = self._choice(last, self.marker(row['id'], row['assignee']), row['assignee'])
            return machine is not None
        except (sqlite3.Error, ValueError, TypeError, AttributeError, KeyError):
            return False

    def marker(self, task, profile):
        """Freeze the tick's restrictions for pending estimates and the submitter."""
        marker = {'paused': list(self.paused)} if self.paused else {}
        last, run = self._last(task, profile)
        if self.helper is not None:
            marker['helper_digest'] = self.helper
        if run and self._refused((task, profile), last):
            marker['untried'] = last.get('untried', [])
            if last.get('retry_timeouts'):
                marker['retry_timeouts'] = last['retry_timeouts']
                marker['untried'] = marker['untried'] + last['retry_timeouts']
        return marker

    def _refused(self, key, last):
        """True while the last refusal still restricts a remote_only start.

        A card edit, a worker running or new helper bytes reset the fleet for this card. A refusal in an
        ordinary start never counts: the card went on to work, so its branch or PR moved.
        """
        if last.get('machine') and not last.get('reason'):
            return False
        info = self.marks.get(key)
        if info is None:
            return True
        event, marked = info
        if not marked or self.changes.get(key[0], 0) > event:
            return False
        # A readable helper gives pre-digest receipts one fresh try.
        return self.helper is None or self.helper == last.get('helper_digest')

    def _choice(self, last, marker, profile):
        if marker.get('untried') == []:
            return None, 0
        machines = [m for m in _machines(self.cfg, last, marker.get('untried'))
                    if m['name'] not in marker.get('paused', ())]
        return _free(machines, self.used, profile, self.by_profile)

    def started(self, task, profile, marked=False, conn=None, marker=None):
        """Charge a pending start now so later rows cannot reuse its place this tick."""
        if profile in self.cfg['profiles']:
            try:
                last, _ = _previous(conn, task, profile) if conn else self._last(task, profile)
                if marker is None:
                    marker = self.marker(task, profile) if marked else {}
                machine, _ = self._choice(last, marker, profile)
            except (sqlite3.Error, ValueError, TypeError, AttributeError, KeyError):
                machine, _ = _free(self.cfg['machines'], self.used, profile, self.by_profile)
            if machine:
                self._count(machine['name'], profile, marked)


def remote_places(conn, board=None):
    """Estimate once per pressured board, counting unplaced runs and failing closed on config errors."""
    try:
        cfg = _config()
        if cfg.get('enabled') is not True or not isinstance(cfg['profiles'], list) or not isinstance(cfg['machines'], list):
            return None
        fields = [*cfg['profiles'], cfg['prepare'], cfg['github_token_env']]
        if cfg.get('workspaces') is not None:
            if not isinstance(cfg['workspaces'], list):
                return None
            fields.extend(cfg['workspaces'])
        timeout = cfg.get('prepare_timeout_seconds', 90)
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            return None
        for m in cfg['machines']:
            if type(m.get('enabled', True)) is not bool or type(m['max_running']) is not int or m['max_running'] < 0:
                return None
            fields.extend([m['name'], m['host'], m['user']])
            _validate_profile_limits(m)
        if not all(isinstance(s, str) and s.strip() for s in fields):
            return None
        from hermes_cli import kanban_db_dispatch as dispatch
        places = _Places(conn, cfg, board)
        dispatch.count_running_tasks_other_boards(board, count=places._read)
        return places
    except (Exception, SystemExit):  # health: allow BLE001 -- unreadable config cannot lift the hold
        return None


def _reserved_places(conn):
    # Count the latest receipt per running attempt, including unfinished reservations.
    used, by_profile = Counter(), Counter()
    for name, profile, count in conn.execute("""SELECT json_extract(e.payload,'$.machine'), r.profile, count(*) FROM task_runs r
            JOIN task_events e ON e.id=(SELECT max(id) FROM task_events WHERE task_id=r.task_id
                AND run_id=r.id AND kind='remote_commands') WHERE r.status='running' GROUP BY 1,2"""):
        used[name] += count
        by_profile[name, profile] = count
    return used, by_profile


def _reserve(conn, cfg, task, run, previous, failures, marker, candidates):
    profile = os.environ.get('HERMES_PROFILE')
    enabled = cfg.get('enabled') is True and isinstance(cfg.get('profiles'), list) and profile in cfg['profiles']
    returning = previous.get('keeps_work') is True
    if not enabled and not returning:
        return None, [], 0
    with kb.write_txn(conn):
        # Recheck under the slot lock: concurrent submitters must not prepare twice.
        row = kb._latest_event(conn, task, 'remote_commands', run)
        if failures:
            # Replace only our own unfinished reservation, never a newer run's history.
            if not conn.execute('SELECT 1 FROM tasks WHERE id=? AND current_run_id=?', (task, run)).fetchone():
                return None, None, 0
            if not row or json.loads(row[0]) != {'machine': next(reversed(failures))}:
                return None, None, 0
        elif row:
            return None, None, 0
        used, by_profile = _reserved_places(conn)
        machines = [m for m in _machines(cfg, previous) if m['name'] not in failures]
        free, count = _free(machines, used, profile, by_profile) if enabled else (None, 0)
        if failures and not free:
            return None, [], 0
        flags = []
        machine = free
        if returning:
            # An interrupted reservation must still point the next attempt at the only copy.
            machine = machines[0]
            flags = ['--returning'] if free else ['--returning', '--no-place']
        # A competing claim can take the retry's last place before we ask the helper.
        reservation = {'machine': machine['name']} if machine else _no_place(marker, candidates)
        if returning:
            reservation['keeps_work'] = True
        kb._append_event(conn, task, 'remote_commands', reservation, run_id=run)
        return machine, flags, count


def _no_place(marker, candidates):
    # Losing a slot race spends neither a first attempt nor a timeout retry. A first try has no
    # untried list yet, so every enabled candidate stays untried; an empty list would read as spent.
    receipt = {'machine': None, 'reason': 'no free place'}
    retries = marker.get('retry_timeouts', [])
    known = marker['untried'] if 'untried' in marker else [m['name'] for m in candidates if m.get('enabled', True)]
    untried = [name for name in known if name not in retries]
    if untried:
        receipt['untried'] = untried
    if retries:
        receipt['retry_timeouts'] = retries
    return _stamp(receipt, marker)


def _stamp(receipt, marker):
    if receipt.get('reason') and marker.get('helper_digest'):
        receipt['helper_digest'] = marker['helper_digest']
    return receipt


def _receipt(result, failures):
    down = [name for name, error in failures.items() if error.unavailable]
    if down:
        result['unavailable'] = down
    # Keep the refusal visible even when a later machine succeeds (no failure reason on success).
    skipped = {name: error.reason for name, error in failures.items() if error.skipped}
    if skipped:
        result['skipped'] = skipped
    return result


def _try_machines(conn, cfg, task, run, previous, deadline, marker):
    """Return the final receipt or, without one, whether an ordinary start may proceed."""
    # Keep paused machines in the receipt but never reserve them this run.
    candidates = _machines(cfg, previous, marker.get('untried'))
    cfg = dict(cfg, machines=[m for m in candidates if m['name'] not in marker.get('paused', ())])
    failures = {}
    while True:
        # No machine: flags None = not this run's place, do not start; flags [] = no place.
        machine, flags, count = _reserve(conn, cfg, task, run, previous, failures, marker, candidates)
        if not machine:
            if not failures or flags is None:
                return None, flags is not None
            break
        now = time.monotonic()
        if now >= deadline and not flags:
            break
        limit = now + (deadline - now) / count if count > 1 and not flags else deadline
        result = _prepare(cfg, machine, task, run, limit, flags)
        if isinstance(result, dict):
            return _receipt(result, failures), True
        failures[machine['name']] = result
        if flags:
            # Only the original machine can restore retained work, even on exit 6.
            reason = f"waiting for a place on {machine['name']}" if '--no-place' in flags else result.reason
            receipt = _receipt(dict(machine=machine['name'], keeps_work=True, reason=reason), failures)
            return _remaining(receipt, candidates, failures, marker), True
        if count <= 1 or time.monotonic() >= deadline:
            break
    return _remaining(_refusal(cfg, failures), candidates, failures, marker), True


def _refusal(cfg, failures):
    if not failures:
        return {'machine': None, 'reason': 'prepare budget exhausted'}
    # Preserve single-host reasons and leave space for later machines even after noisy stderr.
    reason = next(iter(failures.values())).reason
    if len(cfg['machines']) > 1:
        width = max(5, (240 + len('; ')) // len(failures) - len('; '))
        reason = '; '.join(f'{name[:width // 2]}: {why.reason}'[:width] for name, why in failures.items())
    return _receipt({'machine': None, 'reason': reason[:240]}, failures)


def _remaining(receipt, candidates, failures, marker):
    # A timeout or broken connection gets one retry even when the host answers.
    # Carry unused retries across partial attempts, but never replenish a spent one.
    prior = marker.get('retry_timeouts', [])
    retries = [name for name in prior if name not in failures]
    retries.extend(name for name, error in failures.items() if error.retryable and name not in prior)
    if retries:
        receipt['retry_timeouts'] = retries
    untried = [m['name'] for m in candidates if m.get('enabled', True)
               and m['name'] not in failures and m['name'] not in prior]
    if untried:
        receipt['untried'] = untried
    return receipt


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
            marked = bool(kb._latest_event(conn, params['task_id'], 'remote_only', params['run_id']))
            return _stop(conn, params, 'cannot read remote work location', marked=marked)


def _stop(conn, params, reason, *, marked=False, previous=None):
    with kb.write_txn(conn):
        if marked:
            task, run = params['task_id'], params['run_id']
            if not conn.execute('SELECT 1 FROM tasks WHERE id=? AND current_run_id=?', (task, run)).fetchone():
                return False
            row = kb._latest_event(conn, task, 'remote_commands', run)
            if not row and previous is None:
                previous, _ = _run_history(conn, task, run)
            receipt = json.loads(row[0]) if row else previous or {}
            if not row or not receipt.get('reason'):
                # A bare reservation isn't a placement. Never discard a retained work location.
                failure: dict = dict(machine=None, reason=reason)
                if receipt.get('keeps_work'):
                    failure.update(machine=receipt['machine'], keeps_work=True)
                mark = kb._latest_event(conn, task, 'remote_only', run)
                _stamp(failure, json.loads(mark[0] or '{}'))
                kb._append_event(conn, task, 'remote_commands', failure, run_id=run)
        kb._append_event(conn, params['task_id'], 'worker_stopped',
                         dict(claim_lock=params['claim_lock'], cause=reason), run_id=params['run_id'])
    return False


def _run_history(conn, task, run):
    profile = conn.execute('SELECT profile FROM task_runs WHERE id=?', (run,)).fetchone()[0]
    return _previous(conn, task, profile)


def _place(params, db):
    task, run = params['task_id'], params['run_id']
    with connect_closing(Path(db)) as conn:
        marker = kb._latest_event(conn, task, 'remote_only', run)
        marked = bool(marker)
        previous, last_run = _run_history(conn, task, run)
        if last_run == run:
            if marked and 'cwd' not in previous:
                return _stop(conn, params, 'no prepared remote place', marked=True)
            return not previous.get('keeps_work') or 'cwd' in previous
        optional = not marked and not previous.get('keeps_work')
        try:
            if optional:
                conn.execute('PRAGMA busy_timeout=50')
            cfg = _config()
            for machine in cfg.get('machines', []):
                _validate_profile_limits(machine)
            restrictions = json.loads(marker[0] or '{}') if marker else {}
            deadline = time.monotonic() + float(cfg.get('prepare_timeout_seconds', 90))
            placement, optional_start = _try_machines(conn, cfg, task, run, previous, deadline, restrictions)
            if not placement:
                if marked:
                    return _stop(conn, params, 'no remote place', marked=True, previous=previous)
                return optional_start
            with kb.write_txn(conn):
                # A slow helper must never overwrite the next attempt's work location.
                if not conn.execute('SELECT 1 FROM tasks WHERE id=? AND current_run_id=?', (task, run)).fetchone():
                    return False
                kb._append_event(conn, task, 'remote_commands', _stamp(placement, restrictions), run_id=run)
            if 'cwd' in placement or (not marked and not placement.get('keeps_work')):
                return True
            reason = placement['reason']
        except (Exception, SystemExit):  # health: allow BLE001 -- placement is optional only before remote work exists
            if optional:
                return True
            reason = 'cannot prepare remote commands' if marked else 'cannot prepare retained remote work'
        return _stop(conn, params, reason, marked=marked, previous=previous)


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
        # Reservations and failed retries can hide an earlier opt-out in the latest receipt.
        no_token = conn.execute("""SELECT 1 FROM task_events WHERE task_id=? AND kind='remote_commands'
            AND json_type(payload, '$.github_token')='false' LIMIT 1""", (task,)).fetchone()
        if no_token:
            terminal.pop('TERMINAL_SSH_TOKEN_NAME', None)
            terminal['TERMINAL_SSH_EXCLUDE_TOKEN'] = remote['github_token_env']
        else:
            terminal['TERMINAL_SSH_TOKEN_NAME'] = remote['github_token_env']
        terminal.update(TERMINAL_ENV='ssh', TERMINAL_SSH_HOST=remote['host'], TERMINAL_SSH_USER=remote['user'],
                        TERMINAL_CWD=remote['cwd'], TERMINAL_SSH_SYNC_FILES='false', TERMINAL_SSH_RUN=f'{task}:{run}',
                        TERMINAL_SSH_EXPORTS=json.dumps(remote['env']))
        policy['terminal_json'] = json.dumps(terminal)
    except Exception as exc:  # health: allow BLE001 -- only fall back if the board records it
        if remote.get('keeps_work'):
            raise
        # The latest placement also controls slot accounting and workspace copy-back.
        reason = f'missing {exc.args[0]}' if isinstance(exc, KeyError) else type(exc).__name__
        with kb.write_txn(conn):
            kb._append_event(conn, task, 'remote_commands', {'machine': None, 'reason': f'local: bind failed ({reason})'}, run_id=run)


def _reachable(terminal, *, timeout=15):
    from tools.environments.ssh import excluded_token_names, token_free_env
    # Probe independently: a dead multiplexed connection may still be hanging on a command.
    target = f"{terminal['TERMINAL_SSH_USER']}@{terminal['TERMINAL_SSH_HOST']}"
    # SSH requires whole seconds; the subprocess still enforces the exact budget.
    cmd = ['ssh', '-oControlPath=none', '-oBatchMode=yes', f'-oConnectTimeout={min(10, math.ceil(timeout))}']
    if terminal.get('TERMINAL_SSH_KEY'):
        cmd.extend(['-i', terminal['TERMINAL_SSH_KEY']])
    if terminal.get('TERMINAL_SSH_PORT', '22') != '22':
        cmd.extend(['-p', str(terminal['TERMINAL_SSH_PORT'])])
    try:
        return subprocess.run([*cmd, target, 'true'], env=token_free_env(excluded_token_names(terminal)),
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, check=False).returncode == 0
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
