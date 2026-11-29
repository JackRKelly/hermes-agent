"""Block routing: the target status and payload for :func:`kanban_db.block_task`.

``dependency`` waits in ``todo`` for ``recompute_ready``, never in the human ``blocked`` bucket.
Every other kind counts same-kind re-blocks (blocked -> unblocked -> re-block) and routes to
``triage`` at ``BLOCK_RECURRENCE_LIMIT``, except a Jack park. A Captain continue handoff is held
to ``CONTINUE_RECURRENCE_LIMIT`` by its own run of handoffs in a row (``continue_streak``).
"""

from __future__ import annotations

import sqlite3
from typing import Optional


def route_block(
    kind: Optional[str], reason: Optional[str], source_status: str, *,
    prev_kind: Optional[str], prev_recurrences: int, conn: sqlite3.Connection, task_id: str,
) -> tuple[str, str, str, tuple, dict]:
    """``(new_status, event_kind, set_sql, params, payload)`` for :func:`kanban_db.block_task`."""
    from hermes_cli import kanban_db as _kb
    from hermes_cli import kanban_jack_park as jp

    payload = {"reason": reason, "kind": kind, "source_status": source_status}
    if kind == "dependency":
        return "todo", "dependency_wait", "block_kind    = ?", (kind,), payload
    recurrences = prev_recurrences + 1 if prev_kind == kind else 1
    set_sql = "block_kind    = ?,\n                       block_recurrences = ?"
    payload = {"reason": reason, "kind": kind, "recurrences": recurrences, "source_status": source_status}
    count, limit = recurrences, _kb.BLOCK_RECURRENCE_LIMIT
    if jp.is_captain_continue_reason(reason):
        count = payload["continues"] = jp.continue_streak(conn, task_id) + 1
        limit = jp.CONTINUE_RECURRENCE_LIMIT
    if count >= limit and not jp.is_jack_park_reason(reason):
        payload["limit"] = limit
        return "triage", "block_loop_detected", set_sql, (kind, recurrences), payload
    return "blocked", "blocked", set_sql, (kind, recurrences), payload
