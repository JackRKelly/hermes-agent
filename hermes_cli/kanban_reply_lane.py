"""Reserved first dispatch for monitor-stamped inbound reply drafts only."""
from __future__ import annotations

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_provider_holds as holds

# These writers also create *non*-reply cards. Require their exact source key in
# the header, outside quoted content, in addition to native creation provenance.
SOURCES = {'email-monitor': ('email:',), 'slack-support-monitor': ('slack-support:slack:',),
           'message-monitor': ('msg:slack:', 'msg:imessage:', 'msg:sms:', 'msg:gvoice:', 'msg:linkedin:')}
ROTATOR = {'claude-rotate-watch', 'claude-pace', 'claude-rotate-watch+claude-pace'}
# Only the monitors' designated drafters may bypass normal profile caps.
DRAFT_ASSIGNEES = ('support-captain', 'main-captain', 'planner')
# Require the monitors' explicit model pin rather than inheriting a profile default.
DRAFT_MODEL = 'sonnet'
# Keep a first draft from monopolizing the reserved slot.
DRAFT_MAX_ITERATIONS = 12


def conversation(row):
    """Return the transport conversation, shared across the two Slack monitors."""
    key = row['idempotency_key'] or ''
    body = row['body'] or ''
    if body.startswith('[customer-origin] '):
        body = body.partition('\n')[2]
    if (row['assignee'] not in DRAFT_ASSIGNEES
            or not key.startswith(SOURCES.get(row['created_by'], ()))
            or not body.startswith('[reply-draft] ' + key + '\n')):
        return None
    thread, _, message = key.rpartition(':')
    return thread.removeprefix('msg:').removeprefix('slack-support:') if message else None


def claim_exception(conn, task_id, assignee, lane, settings):
    """Keep opted-in replies and approved sends moving during a profile wind-down."""
    from hermes_cli.kanban_db_dispatch_caps import _fast_lane_rows_sql

    if not settings:
        return False
    if lane == 'send':
        return settings.approved_sends > 0
    if not settings.reply_only or not settings.created_by or assignee not in DRAFT_ASSIGNEES:
        return False
    if lane == 'reply':
        return True
    # A full run can come through any lane. Don't extend the exception to later
    # runs (e.g. an approval) or trust a copied header on a worker-created card.
    previous = kb.latest_run(conn, task_id)
    if not previous or previous.outcome != 'reply_handoff':
        return False
    row = conn.execute(
        f"SELECT t.* FROM tasks t WHERE t.id=? AND t.assignee=? AND {_fast_lane_rows_sql(settings)}",
        (task_id, assignee, *settings.created_by)).fetchone()
    return bool(row and conversation(row))


def eligible_rows(conn, settings, trusted):
    """No second fast claim, including after approval; never resume a human park."""
    return conn.execute(
        f"SELECT t.* FROM tasks t WHERE t.status IN ('ready','scheduled','triage','running') AND {trusted} "
        "AND t.provider_override IS NULL AND t.model_override=? AND t.workspace_kind='scratch' AND coalesce(t.goal_mode,0)=0 AND (t.status='running' OR "
        "(t.claim_lock IS NULL AND NOT EXISTS (SELECT 1 FROM task_events e WHERE e.task_id=t.id AND "
        "(e.kind='owner_admitted' OR (e.kind='blocked' AND e.payload LIKE '%[awaiting-approval:%'))))) "
        "ORDER BY t.created_at, t.id", (*settings.created_by, DRAFT_MODEL)).fetchall()


def resume(conn, row):
    """Lift only machine backoffs before admission, once, under the board write lock."""
    if row['status'] == 'ready':
        return True
    from hermes_cli.kanban_pause import allowed
    with kb.write_txn(conn):
        if not allowed(conn, row['id']):  # the pause may have committed after lane selection
            return False
        event = conn.execute('SELECT kind,payload FROM task_events WHERE task_id=? ORDER BY id DESC LIMIT 1',
                             (row['id'],)).fetchone()
        if not event or event['kind'] not in ('scheduled', 'block_loop_detected'):
            return False
        data = kb._json_dict(event['payload'])
        if event['kind'] == 'scheduled' and 'backoff' not in str(data.get('reason', '')).lower():
            return False
        if '[awaiting-approval:' in str(data):
            return False
        if not conn.execute("UPDATE tasks SET status='ready' WHERE id=? AND status=? AND claim_lock IS NULL "
                            "AND current_run_id IS NULL AND NOT EXISTS (SELECT 1 FROM task_events WHERE "
                            "task_id=? AND kind='reply_resumed')", (row['id'], row['status'], row['id'])).rowcount:
            return False
        kb._append_event(conn, row['id'], 'reply_resumed', {'from': row['status']})
        return True


def capacity(conn, row):
    """Soft pacing isn't exhaustion. Respect manual stops and the rotator's hard wall."""
    hold = holds.hold_for_card(conn, row['id'], row['assignee'])
    return not hold or (hold['set_by'] in ROTATOR and not hold.get('exhausted'))


def claim(conn, task_id, assignee, ttl_seconds):
    """Recheck provenance in the claim transaction and bind the budget to this run only."""
    from hermes_cli.kanban_db_dispatch_caps import FastLaneSettings, _fast_lane_rows_sql
    settings = FastLaneSettings(tuple(SOURCES), 1)

    def check(db):
        rows = eligible_rows(db, settings, _fast_lane_rows_sql(settings))
        row = next((r for r in rows if r['id'] == task_id and r['status'] == 'ready'), None)
        if not row or row['assignee'] != assignee or not conversation(row):
            raise StaleReply
        if any(r['status'] == 'running' and conversation(r) == conversation(row) for r in rows):
            raise StaleReply
        return {'reply_draft': True}

    try:
        return kb.claim_task(conn, task_id, ttl_seconds=ttl_seconds, before_claim=check)
    except StaleReply:
        return None


class StaleReply(Exception):
    """Another dispatcher or an operator changed the candidate before the claim."""


def is_draft_run(conn, task_id, run_id):
    """Use the worker's original claim, even if a successor already owns the card."""
    if run_id is None:
        return False
    event = kb._latest_event(conn, task_id, 'claimed', run_id)
    return kb._json_dict(kb._row_get(event, 'payload')).get('reply_draft') is True


def handoff(conn, task_id, run_id, reason):
    """Release a restricted worker without charging a failure or signalling its process."""
    with kb.write_txn(conn):
        # A park, completion or earlier handoff wins over a late last-turn exit.
        if not conn.execute(
            "UPDATE tasks SET status='ready', claim_lock=NULL, claim_expires=NULL, "
            "worker_pid=NULL, worker_started_at=NULL, last_heartbeat_at=NULL "
            "WHERE id=? AND status='running' AND current_run_id=?", (task_id, run_id),
        ).rowcount:
            return False
        kb._end_run(conn, task_id, outcome='reply_handoff', status='released', summary=reason)
        kb._append_event(conn, task_id, 'reply_handoff', {'reason': reason}, run_id=run_id)
        return True


def limit_draft(agent, workspace, source=''):
    """Shorten both loop and shared budget; never increase a smaller profile limit."""
    agent.max_iterations = min(agent.max_iterations, DRAFT_MAX_ITERATIONS)
    agent.iteration_budget.max_total = min(agent.iteration_budget.max_total, agent.max_iterations)
    from hermes_cli.kanban_reply_tools import draft_guard
    # Set execution policy and advertised schemas together, before the first prompt.
    allowed = {'skill_view', 'kanban_block', 'kanban_complete', 'action_item_add', 'terminal', 'write_file'}
    agent.tools = [tool for tool in agent.tools if tool['function']['name'] in allowed]
    agent.valid_tool_names = {tool['function']['name'] for tool in agent.tools}
    agent._cached_system_prompt = agent._cached_system_prompt_static = None
    agent._reply_guard = draft_guard(workspace, source)


def dispatch(conn, settings, trusted, result, kwargs):
    """Reserve this pool before normal caps; never let overflow fall through unbounded."""
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli.kanban_db_dispatch_caps import FastLaneOutcome
    rows = [(row, conversation(row)) for row in eligible_rows(conn, settings, trusted)]
    busy = [key for row, key in rows if key and row['status'] == 'running']
    waiting = [(row, key) for row, key in rows if key and row['status'] != 'running']
    if not waiting:
        return FastLaneOutcome()
    pressure = kbd._memory_pressure_level()
    slots = settings.max_running - len(busy)
    if pressure in ('critical', 'elevated'):
        slots = min(slots, int(pressure == 'elevated'))
    for row, key in waiting:
        if slots <= 0:
            break
        if key in busy or not capacity(conn, row):
            continue
        if not kwargs['dry_run'] and not resume(conn, row):
            continue
        owner = row['assignee']
        if kbd._dispatch_lane_task(conn, row, owner, result, lane='reply', **{**kwargs, 'per_profile_cap': None}):
            busy.append(key)
            slots -= 1
            result.fast_lane_spawned.append(row['id'])
            counts = kwargs['per_profile_running']
            counts[owner] = counts.get(owner, 0) + 1
    return FastLaneOutcome(frozenset(row['id'] for row, _ in waiting), pressure)
