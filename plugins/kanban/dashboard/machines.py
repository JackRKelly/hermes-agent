"""Command locations, not agent hosts. Never send SSH receipts in board summaries."""
from collections import defaultdict

from hermes_cli import kanban_db as kb, kanban_db_dispatch as dispatch, kanban_remote_commands as remote


def _label(name, labels):
    if name in labels:
        return labels[name]
    if name.lower() in ("pc", "windows-pc", "windows"):
        return "Windows"
    return name.replace("-", " ").replace("_", " ").title()


def _labels(cfg):
    return {m["name"]: m["label"].strip() for m in cfg.get("machines", [])
            if isinstance(m.get("label"), str) and m["label"].strip()}


def command_machines(events):
    """Resolve each run independently, including later fallback after remote preparation."""
    latest = defaultdict(dict)
    for event in events:
        if event.run_id and event.kind in ("remote_commands", "worker_bound", "remote_only", "worker_stopped"):
            by_kind = latest[event.run_id]
            if event.kind not in by_kind or by_kind[event.kind].id < event.id:
                by_kind[event.kind] = event
    if not latest:
        return {}
    try:
        labels = _labels(remote._config())
    except (Exception, SystemExit):  # health: allow BLE001 -- optional display names must not break board reads
        labels = {}
    return {run: _location(history, labels) for run, history in latest.items()}


def _location(history, labels):
    receipt = history.get("remote_commands")
    data = receipt.payload if receipt and isinstance(receipt.payload, dict) else {}
    name = data.get("machine")
    # A bare reservation (even keeps_work) isn't proof the helper prepared a workspace.
    if isinstance(name, str) and name and data.get("cwd") and not data.get("reason"):
        return _label(name, labels)
    if name or data.get("keeps_work"):
        return None
    # spawned is only the submitter. A bound worker may have fallen back at bind time.
    if "worker_bound" in history:
        return "Main Mac"
    if data.get("reason") and "remote_only" not in history and "worker_stopped" not in history:
        return "Main Mac"
    return None


def current_runs(conn, tasks):
    """Use only the visible run IDs, not every finished task, for the clock and location."""
    ids = [t.current_run_id for t in tasks if t.current_run_id is not None]
    if not ids:
        return {}, {}
    marks = ','.join('?' for _ in ids)
    rows = conn.execute(f"""SELECT r.id AS rid, r.started_at, e.id, e.task_id, e.run_id, e.kind, e.payload, e.created_at
        FROM task_runs r LEFT JOIN task_events e ON e.run_id=r.id AND e.task_id=r.task_id
        AND e.kind IN ('remote_commands','remote_only','worker_bound','worker_stopped')
        WHERE r.id IN ({marks})""", ids).fetchall()
    return ({r['rid']: r['started_at'] for r in rows},
            command_machines(kb.Event.from_row(r) for r in rows if r['id'] is not None))


def capacity(conn, cap):
    """Same host-wide slot accounting as caps show, including provisional reservations."""
    places = remote.remote_places(conn)
    main = places.main if places else dispatch.count_running_tasks(conn) + dispatch.count_running_tasks_other_boards()
    line = [{"label": "Main Mac", "running": main, "limit": cap}]
    if places:
        labels = _labels(places.cfg)
        for machine in places.cfg['machines']:
            name = machine['name']
            line.append({"label": _label(name, labels), "running": places.placed[name],
                         "limit": machine['max_running'] if machine.get('enabled', True) else 0})
    return line
