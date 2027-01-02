"""Place only the model loop. A desk receipt deliberately has no command cwd or token setting."""
from hermes_cli import kanban_db as kb, kanban_whole_agent as whole


def profiles(cfg):
    """Reject the entire list on a malformed entry, never match substrings."""
    names = cfg.get('commands_at_desk')
    if isinstance(names, list) and all(isinstance(p, str) and p.strip() == p and p for p in names):
        return frozenset(names)
    return frozenset()


def _eligible(conn, task, profile):
    return conn.execute("""SELECT 1 FROM tasks WHERE id=? AND assignee=? AND workspace_kind='scratch'
        AND title NOT LIKE '%[main-mac-only]%' AND coalesce(body,'') NOT LIKE '%[main-mac-only]%'
        AND NOT EXISTS (SELECT 1 FROM task_comments WHERE task_id=tasks.id AND body LIKE '%[main-mac-only]%')""",
                        (task, profile)).fetchone() is not None


def choice(places, profile):
    """Use the fleet's normal room ranking after checking whole-agent slots and pauses."""
    from hermes_cli.kanban_remote_commands import _free
    machines = [m for m in places.cfg['machines'] if m['name'] not in places.paused
                and places.agents[m['name'], profile] < whole._limit(m, profile)]
    return _free(machines, places.used, profile, places.by_profile)[0]


def candidate(places, task, profile):
    """Probe at most once per machine/profile per pressured tick. Never hold a DB lock over SSH."""
    if not _eligible(places.conn, task, profile):
        return None
    machine = choice(places, profile)
    if not machine:
        return None
    key = machine['name'], profile
    if key not in places.ready:
        places.ready[key], _ = whole._ready(places.cfg.get('agent_ready'), *key)
    ready = places.ready[key]
    if ready:
        return dict(machine=machine['name'], host=machine['host'], user=machine['user'],
                    commands_at_desk=True, agent='there', **ready)
    return None


def place(conn, params, cfg, profile, marked, previous):
    """An ordinary start has local room. A conditional start must give its claim back on any miss."""
    from hermes_cli import kanban_remote_commands as remote
    task = params['task_id']
    if previous.get('keeps_work'):
        return remote._stop(conn, params, 'retained remote work', marked=marked, previous=previous)
    places = remote.remote_places(conn, params.get('board'), binding=True)
    if places and profile in places.desk and profile in profiles(cfg):
        receipt = candidate(places, task, profile)
        if receipt and _reserve(conn, params, profile, receipt, places.cfg):
            return True
    return not marked or remote._stop(conn, params, 'no ready desk place', marked=True)


def _reserve(conn, params, profile, receipt, cfg):
    from hermes_cli import kanban_remote_commands as remote
    from hermes_cli.kanban_db_connect import _dispatch_tick_lock
    from hermes_constants import get_default_hermes_root
    task, run = params['task_id'], params['run_id']
    # Serialize the cross-board recount and receipt, not the readiness probe.
    with _dispatch_tick_lock(get_default_hermes_root() / 'desk-placement') as acquired:
        if not acquired:
            return False
        with kb.write_txn(conn):
            if not conn.execute("SELECT 1 FROM tasks WHERE status='running' AND id=? AND current_run_id=? AND claim_lock=?",
                                (task, run, params['claim_lock'])).fetchone() or not _eligible(conn, task, profile):
                return False
            if kb._latest_event(conn, task, 'remote_commands', run):
                return False
            places = remote.remote_places(conn, params.get('board'), binding=True)
            name = receipt['machine']
            if not places or places.cfg != cfg or (choice(places, profile) or {}).get('name') != name:
                return False
            kb._append_event(conn, task, 'remote_commands', receipt, run_id=run)
            return True
