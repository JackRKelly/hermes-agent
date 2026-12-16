"""Synchronous pre-claim model routing for the dispatcher's ready and review lanes.

Why: a card's provider/model is read from the row (``model_override`` /
``provider_override``) when the worker session starts, but any router that writes
that decision after the claim commits is too late for a card the dispatcher claims
within seconds (reviewer hand-offs mostly are). A plugin therefore registers the
``kanban_pre_claim_route`` hook; the dispatcher asks it for a route just before the
claim and writes the route into the SAME transaction as the claim, so the worker
always spawns on the routed model.

Contract (every rule fails open: the claim proceeds exactly as without a router):

* The hook runs on the dispatcher thread OUTSIDE any write transaction. It is
  pure by contract: no board writes, and any evidence or I/O is the plugin's own.
* The route is applied inside the claim transaction only after revalidation: the
  card is still unclaimed in the lane's source status and none of the inputs the
  route was computed from changed (:func:`_inputs_fingerprint`). A changed card
  raises :class:`RouteStale`, which rolls the claim back; the dispatcher then
  re-routes from the fresh row once and, if the card moved again, claims with no
  route rather than loop.
* A route the override policy refuses for the card's assignee is never applied
  (the same :func:`check_override` the create/handoff/dispatch writers use).
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from typing import Any, Callable, Literal, Optional

from hermes_cli import kanban_db as _kb
from hermes_cli import kanban_override_policy as _kbop

_log = logging.getLogger(__name__)

HOOK_NAME = "kanban_pre_claim_route"

Lane = Literal["ready", "review"]

# Status the lane claims from; a card in any other status is not routable.
_LANE_SOURCE_STATUS: dict[str, str] = {"ready": "ready", "review": "review"}

# Re-route attempts after a stale revalidation (compute + claim, twice), then fail open.
_MAX_ROUTE_ATTEMPTS = 2


@dataclass(frozen=True)
class PreclaimRoute:
    """A router's decision for one claim."""

    provider: str
    model: str
    reason: str


class RouteStale(Exception):
    """The card changed (or was claimed) between routing and the claim transaction."""


def _inputs_fingerprint(conn: sqlite3.Connection, task_id: str) -> Optional[tuple]:
    """Everything a route may depend on: lane state, assignee, current override and the
    newest event id (any comment, edit or hand-off appends one). None when the row is gone."""
    row = conn.execute(
        "SELECT status, claim_lock, assignee, model_override, provider_override, "
        "(SELECT MAX(id) FROM task_events WHERE task_id = tasks.id) AS last_event "
        "FROM tasks WHERE id = ?", (task_id,),
    ).fetchone()
    return None if row is None else tuple(row)


def _snapshot(task: Any) -> dict[str, Any]:
    """Read-only view handed to the hook: a plain dict, never the live ``Task``."""
    fields = (
        "id", "title", "body", "assignee", "status", "tenant", "skills", "branch_name",
        "workspace_kind", "model_override", "provider_override", "reasoning_effort",
        "completion_contract", "priority", "created_by",
    )
    return {name: getattr(task, name, None) for name in fields}


def _coerce(result: Any) -> Optional[PreclaimRoute]:
    """First well-formed route from the hook results; anything else is ignored."""
    for item in result or ():
        data = item if isinstance(item, dict) else getattr(item, "__dict__", {})
        provider, model = str(data.get("provider") or "").strip(), str(data.get("model") or "").strip()
        if provider and model:
            return PreclaimRoute(provider, model, str(data.get("reason") or "").strip())
    return None


def compute_route(conn: sqlite3.Connection, task_id: str, lane: str, assignee: Optional[str]) -> Optional[Callable[[sqlite3.Connection], None]]:
    """Ask the hook for a route and return the in-transaction applier, or None to claim as today.

    Read-only on the board. Never raises: a missing hook, a raising hook, a malformed
    or policy-refused route and an unroutable card all return None.
    """
    source_status = _LANE_SOURCE_STATUS.get(lane)
    try:
        from hermes_cli.lifecycle import has_hook, invoke_hook

        if source_status is None or not has_hook(HOOK_NAME):
            return None
        task = _kb.get_task(conn, task_id)
        before = _inputs_fingerprint(conn, task_id)
        if task is None or before is None or task.status != source_status or task.claim_lock:
            return None
        route = _coerce(invoke_hook(
            HOOK_NAME, task_id=task_id, lane=lane, assignee=assignee, board=_kb.get_current_board(),
            task=_snapshot(task),
        ))
        if route is None:
            return None
        refusal = _kbop.check_override(assignee, route.model, route.provider)
        if refusal:
            _log.warning("kanban pre-claim route for %s refused by override policy: %s", task_id, refusal)
            return None
        if (route.model, route.provider) == (task.model_override, task.provider_override):
            return None  # already on the routed model: nothing to write
    except Exception:  # health: allow BLE001 -- fail open: a router bug must never block a claim (untrusted plugin code)
        _log.warning("kanban pre-claim route for %s failed; claiming unrouted", task_id, exc_info=True)
        return None

    def apply(txn_conn: sqlite3.Connection) -> None:
        """Run inside the claim transaction: revalidate, then write the route and its event."""
        if _inputs_fingerprint(txn_conn, task_id) != before:
            raise RouteStale(task_id)
        txn_conn.execute(
            "UPDATE tasks SET model_override = ?, provider_override = ? WHERE id = ?",
            (route.model, route.provider, task_id),
        )
        _kb._append_event(txn_conn, task_id, "preclaim_routed", {
            "lane": lane, "provider": route.provider, "model": route.model, "reason": route.reason,
            "previous_provider": task.provider_override, "previous_model": task.model_override,
        })

    return apply


def claim_routed(
    conn: sqlite3.Connection, task_id: str, assignee: Optional[str], lane: str, *, ttl_seconds: Optional[int],
) -> Optional[_kb.Task]:
    """Override backstop, route, then claim the card; the dispatcher's one claim call.

    The backstop runs first so a refused stale override is already gone (and its event
    written) before the fingerprint is taken. ``claim_*`` are looked up on ``_kb`` at
    call time so tests and callers that patch them keep working.
    """
    _kbop.backstop_override(conn, task_id, assignee)
    claim = _kb.claim_review_task if lane == "review" else _kb.claim_task
    for _ in range(_MAX_ROUTE_ATTEMPTS):
        apply = compute_route(conn, task_id, lane, assignee)
        if apply is None:
            break
        try:
            return claim(conn, task_id, ttl_seconds=ttl_seconds, before_claim=apply)
        except RouteStale:
            _log.info("kanban pre-claim route for %s went stale before the claim; re-routing", task_id)
    return claim(conn, task_id, ttl_seconds=ttl_seconds)
