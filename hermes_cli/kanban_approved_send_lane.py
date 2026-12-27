"""Reserved dispatch for sends Jack already approved (``kanban.fast_lane.approved_sends``).

An approved send is one short step that Jack is waiting on, yet it sits in ``ready`` behind every
other card: the profile cap, ``max_spawn`` and the host cap were all full when t_e29b22fb waited
four minutes after approval. This lane spawns such a card past those caps, at most
``max_running`` at once. Slack, email and LinkedIn sends are moving to plain code; texts, Google
Voice and any send the code hands back still need a worker, and that worker needs a free slot.

The lane only decides who runs FIRST. It is never proof of approval: the worker verifies the
approval itself (``tools/action_item_decision.verify``), so a forged comment that wins the slot
still sends nothing. The reply-draft lane (:mod:`hermes_cli.kanban_reply_lane`) keeps excluding any
card that was ever parked for approval, because its 12-step limit and restricted tools do not fit
a send; this lane gives the worker its normal tools and step limit.
"""
from __future__ import annotations

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_repark import latest_park_event

# The two machine gates a worker acts on once Jack approves. A merge or an ``other`` item is read
# by another executor, so it never takes this slot.
SEND_GATES = ("[awaiting-approval:send-email]", "[awaiting-approval:send-message]")
# Anything that ends one approval: the send happened, failed, was refused or was withdrawn.
SPENT = ("[action-done", "[action-failed", "[jack-rejected", "[action-item-withdrawn")


def approved_send(conn, row) -> bool:
    """True when ``row``'s latest park is a send gate that Jack approved on the web app and that
    nothing has spent. Reads only the card's own park and comments; a stricter check is the
    worker's.
    """
    from tools.action_item_decision import WEBAPP_AUTHOR, parse_decision

    park = latest_park_event(conn, row["id"])
    if park is None or park["kind"] != "blocked":
        return False
    reason = str(kb._json_dict(park["payload"]).get("reason") or "").lstrip()
    if not reason.startswith(SEND_GATES):
        return False
    # The item id ends in ``<card>@<park event id>``: an approval of an older park names another id.
    suffix = f"{row['id']}@{park['id']}"
    approval = None
    # By id, not created_at: a same-second approval and result must keep their real order.
    for comment in sorted(kb.list_comments(conn, row["id"]), key=lambda c: c.id):
        if approval is not None:
            if comment.body.lstrip().startswith(SPENT):
                return False
            continue
        decision = parse_decision(comment.body)
        if (comment.author == WEBAPP_AUTHOR and comment.created_at >= park["created_at"]
                and decision and decision["prefix"] == "approved"
                and decision["id"].partition(":")[2] == suffix
                and decision["params"].get("source", "").startswith("webapp:")):
            approval = comment
    return approval is not None


def eligible_rows(conn) -> list:
    """Approved sends, ready or running, in dispatch order (priority, then age)."""
    from tools.action_item_decision import WEBAPP_AUTHOR

    # Cheap pre-filter in SQL so the per-card comment walk runs only for cards that carry an approval.
    rows = conn.execute(
        "SELECT t.* FROM tasks t WHERE t.status IN ('ready','running') AND t.assignee IS NOT NULL "
        "AND t.assignee != '' AND (t.status = 'running' OR t.claim_lock IS NULL) AND EXISTS ("
        "SELECT 1 FROM task_comments c WHERE c.task_id = t.id AND c.author = ? "
        "AND c.body LIKE '[jack-approved:%') ORDER BY t.priority DESC, t.created_at ASC, t.rowid ASC",
        (WEBAPP_AUTHOR,)).fetchall()
    return [row for row in rows if approved_send(conn, row)]


def dispatch(conn, max_running: int, result, kwargs):
    """Spawn waiting approved sends into the reserved slots, ahead of and past the normal caps.

    Skipped here, as for the reply lane: ``max_in_progress``, ``max_spawn`` and the per-profile cap.
    Kept: critical memory pressure (nothing spawns), the disk hold, the respawn guard, provider
    holds and the breaker, and the normal claim. Cards that miss a slot are returned in
    ``first`` so the normal lanes try them before other ready work.
    """
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli.kanban_db_dispatch_caps import FastLaneOutcome

    rows = eligible_rows(conn)
    busy = sum(1 for row in rows if row["status"] == "running")
    waiting = [row for row in rows if row["status"] == "ready"]
    if not waiting:
        return FastLaneOutcome()
    pressure = kbd._memory_pressure_level()
    if pressure == "critical":
        kbd._kb._log.warning("kanban dispatch: memory pressure is critical; %d approved send(s) wait", len(waiting))
        return FastLaneOutcome(pressure=pressure)
    slots = max_running - busy
    if pressure == "elevated":
        # One new worker per tick in total, and the reply lane may have used it.
        slots = min(slots, 1 - len(result.fast_lane_spawned))
    tried: list[str] = []
    for row in waiting:
        if slots <= 0:
            break
        tried.append(row["id"])
        if kbd._dispatch_lane_task(conn, row, row["assignee"], result, lane="send",
                                   **{**kwargs, "per_profile_cap": None}):
            slots -= 1
            result.fast_lane_spawned.append(row["id"])
            counts = kwargs["per_profile_running"]
            counts[row["assignee"]] = counts.get(row["assignee"], 0) + 1
    first = tuple(row["id"] for row in waiting if row["id"] not in tried)
    return FastLaneOutcome(tried=frozenset(tried), pressure=pressure if pressure == "elevated" else None, first=first)
