"""Jack's urgent cards take the next free slot, past the limit of their profile.

Why: an urgent ``engineering`` card used to wait for one of that profile's cards to end, up to two
hours, while the host total (``max_in_progress``) had room: workers end every minute or two, so the
per-profile limit, not the total, is what made urgent work wait. This lane lets a marked card pass
only that limit.

The mark is a native event (``jack_urgent`` / ``jack_urgent_off``, newest wins) written by
``hermes kanban urgent`` and refused inside a card worker, never a comment or a priority number.

Kept as they are (every spawn goes through ``_dispatch_lane_task``): memory pressure, the disk guard,
the respawn guard, the provider breaker, a manual provider hold and the normal claim. The lane
counts toward ``max_in_progress`` and ``max_spawn``. The rotator's soft pacing hold is the one hold
it skips, by the reply lane's rule (``kanban_reply_lane.capacity``).

Nothing is stored: how many urgent cards run past their limit is worked out from what runs now.
"""
from __future__ import annotations

import sqlite3
from typing import Any, Callable, Mapping, Optional

from hermes_cli import kanban_db as kb

MARK = "jack_urgent"
UNMARK = "jack_urgent_off"
# A card marked urgent never ranks below this, so it also leads the board's own ordering.
URGENT_PRIORITY = 9999

# The newest mark event decides; SQL twin of :func:`current_mark`. Bind nothing.
_IS_URGENT = (f"(SELECT e.kind FROM task_events e WHERE e.task_id = t.id AND e.kind IN ('{MARK}', '{UNMARK}') "
              f"ORDER BY e.id DESC LIMIT 1) = '{MARK}'")


def current_mark(events) -> Optional[dict[str, Any]]:
    """The payload (plus ``at``) of the newest mark event when it is a mark, else ``None``.

    ``events`` are ``kb.list_events`` rows, oldest first.
    """
    for event in reversed(list(events)):
        if event.kind == UNMARK:
            return None
        if event.kind == MARK:
            return {**(event.payload or {}), "at": event.created_at}
    return None


def print_mark(events, fmt_ts: Callable[[int], str]) -> None:
    """``hermes kanban show``'s line for a card marked urgent; prints nothing for any other."""
    if (mark := current_mark(events)) is not None:
        print(f"  Urgent for Jack since {fmt_ts(mark['at'])}: {mark.get('words', '')} ({mark.get('source', '')})")


def set_mark(conn: sqlite3.Connection, task_id: str, *, words: str, source: str, by: str) -> str:
    """Mark ``task_id`` urgent. Returns ``"marked"`` or ``"unchanged"`` (same source already marks it).

    Raises ``ValueError`` for an unknown, done or archived card. Priority is raised, never lowered.
    """
    with kb.write_txn(conn):
        _live_card(conn, task_id)
        mark = current_mark(kb.list_events(conn, task_id))
        if mark is not None and mark.get("source") == source:
            return "unchanged"
        kb._append_event(conn, task_id, MARK, {"words": words, "source": source, "by": by})
        conn.execute("UPDATE tasks SET priority = MAX(priority, ?) WHERE id = ?", (URGENT_PRIORITY, task_id))
    return "marked"


def clear_mark(conn: sqlite3.Connection, task_id: str, *, by: str) -> str:
    """Lift the mark; the priority stays. Returns ``"cleared"`` or ``"unchanged"`` (not marked)."""
    with kb.write_txn(conn):
        _live_card(conn, task_id)
        if current_mark(kb.list_events(conn, task_id)) is None:
            return "unchanged"
        kb._append_event(conn, task_id, UNMARK, {"by": by})
    return "cleared"


def _live_card(conn: sqlite3.Connection, task_id: str) -> None:
    status = kb._task_status(conn, task_id)
    if status is None:
        raise ValueError(f"no such task: {task_id}")
    if status in ("done", "archived"):
        raise ValueError(f"{task_id} is {status}; only a card that can still run can be urgent")


def _lane_status() -> tuple[str, ...]:
    """Review cards count only while review dispatch is on, like the normal lanes."""
    from hermes_cli.kanban_db_dispatch import review_dispatch_enabled
    return ("ready", "review") if review_dispatch_enabled() else ("ready",)


def _waiting(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Urgent cards in ``ready``/``review``, in the normal order (priority, then age)."""
    marks = ",".join("?" for _ in _lane_status())
    return conn.execute(
        f"SELECT t.* FROM tasks t WHERE t.status IN ({marks}) AND t.claim_lock IS NULL AND {_IS_URGENT} "
        "ORDER BY t.priority DESC, t.created_at ASC, t.rowid ASC", _lane_status()).fetchall()


def running_urgent(conn: sqlite3.Connection) -> dict[str, int]:
    """Urgent cards running now, per assignee."""
    return {row["assignee"]: int(row["n"]) for row in conn.execute(
        "SELECT t.assignee, COUNT(*) AS n FROM tasks t WHERE t.status = 'running' AND t.assignee IS NOT NULL "
        f"AND {_IS_URGENT} GROUP BY t.assignee")}


def over_limit(urgent: Mapping[str, int], running: Mapping[str, int], limit: Callable[[str], Optional[int]]) -> int:
    """Urgent runs standing past their profile's limit: the lane slots in use.

    A profile with ``running`` cards over its ``limit`` has ``running - limit`` of them beyond it; at
    most its urgent ones are charged. When another card of the profile ends the number drops, so the
    slot frees itself.
    """
    used = 0
    for who, n in urgent.items():
        cap = limit(who)
        if cap is not None:
            used += min(n, max(running.get(who, 0) - cap, 0))
    return used


def caps_line(conn: sqlite3.Connection, max_running: int, policy: Any) -> str:
    """The one line ``hermes kanban caps`` prints for the lane (empty when the lane is off)."""
    if not max_running:
        return ""
    running = {row["assignee"]: int(row["n"]) for row in conn.execute(
        "SELECT assignee, COUNT(*) AS n FROM tasks WHERE status = 'running' AND assignee IS NOT NULL "
        "GROUP BY assignee")}
    urgent = running_urgent(conn)
    used = over_limit(urgent, running, policy.limit)
    return (f"urgent lane  {used}/{max_running} past a profile limit; {len(_waiting(conn))} waiting, "
            f"{sum(urgent.values())} running")


def dispatch(conn, max_running: int, result, kwargs, room: Optional[Callable[[], Optional[int]]] = None):
    """Start waiting urgent cards past their profile's limit, never past the totals.

    ``max_running`` bounds the urgent cards running beyond their profile's limit, not the urgent
    cards running: one inside its limit takes no lane slot. Cards the lane does not start come back
    in ``first`` so the normal loop tries them before everything else, and in ``urgent`` so the
    review reservation does not hold them back.
    """
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli.kanban_db_dispatch_caps import FastLaneOutcome

    rows = _waiting(conn)
    if not rows:
        return FastLaneOutcome()
    ids = tuple(row["id"] for row in rows)
    pressure = kbd._memory_pressure_level()
    if pressure == "critical":
        kbd._kb._log.warning("kanban dispatch: memory pressure is critical; %d urgent card(s) wait", len(rows))
        return FastLaneOutcome(pressure=pressure, first=ids, urgent=frozenset(ids))
    slots = room() if room is not None else None  # None = no total caps this tick
    if pressure == "elevated":
        # One new worker per tick in total, and the earlier lanes may have used it.
        slots = min(1 - len(result.fast_lane_spawned), slots if slots is not None else 1)
    counts: dict[str, int] = kwargs["per_profile_running"]
    policy = kwargs["per_profile_cap"]
    limit = policy.limit if policy is not None else (lambda _who: None)
    urgent = running_urgent(conn)
    tried: list[str] = []
    for row in rows:
        if slots is not None and slots <= 0:
            break
        who = row["assignee"]
        if not who:  # unassigned: the normal loop applies the default assignee
            continue
        cap = limit(who)
        if cap is not None and counts.get(who, 0) >= cap and over_limit(urgent, counts, limit) >= max_running:
            continue  # the lane is full: it waits, still first
        tried.append(row["id"])
        if kbd._dispatch_lane_task(conn, row, who, result, lane=row["status"], soft_hold_ok=True,
                                   **{**kwargs, "per_profile_cap": None}):
            if slots is not None:
                slots -= 1
            counts[who] = counts.get(who, 0) + 1
            urgent[who] = urgent.get(who, 0) + 1
            result.fast_lane_spawned.append(row["id"])
    left = tuple(i for i in ids if i not in tried)
    return FastLaneOutcome(tried=frozenset(tried), pressure=pressure if pressure == "elevated" else None,
                           first=left, urgent=frozenset(left))
