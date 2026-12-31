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
from collections import Counter
from dataclasses import dataclass, field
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
        label = "Urgent (support rule)" if mark.get("rule") == "support" else "Urgent for Jack"
        print(f"  {label} since {fmt_ts(mark['at'])}: {mark.get('words', '')} ({mark.get('source', '')})")


def valid_evidence(words, source) -> bool:
    """Use the CLI's source format for both hand marks and standing instructions."""
    parts = source.strip().split(":") if isinstance(source, str) else []
    return bool(isinstance(words, str) and words.strip() and len(parts) >= 4 and parts[0] and parts[-1])


def append_mark(conn, task_id, payload):
    """Write the event and priority together inside the caller's validation transaction."""
    kb._append_event(conn, task_id, MARK, payload)
    conn.execute("UPDATE tasks SET priority = MAX(priority, ?) WHERE id = ?", (URGENT_PRIORITY, task_id))


def set_mark(conn: sqlite3.Connection, task_id: str, *, words: str, source: str, by: str) -> str:
    """Mark ``task_id`` urgent. Returns ``"marked"`` or ``"unchanged"`` (same source already marks it).

    Raises ``ValueError`` for an unknown, done or archived card. Priority is raised, never lowered.
    """
    with kb.write_txn(conn):
        _live_card(conn, task_id)
        mark = current_mark(kb.list_events(conn, task_id))
        if mark is not None and mark.get("source") == source:
            return "unchanged"
        append_mark(conn, task_id, {"words": words, "source": source, "by": by})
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


def running_urgent(conn: sqlite3.Connection, exclude=()) -> Counter:
    """Filter by ID: simulated support starts are not in the database to subtract."""
    rows = conn.execute("SELECT t.id, t.assignee FROM tasks t WHERE t.status = 'running' "
                        f"AND t.assignee IS NOT NULL AND {_IS_URGENT}")
    return Counter(row["assignee"] for row in rows if row["id"] not in exclude)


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


@dataclass
class Lane:
    """One tick's waiting cards and running counts, including simulated starts in a dry run."""

    maximum: int
    support: bool = False
    rows: list[sqlite3.Row] = field(default_factory=list)
    answers: set[str] = field(default_factory=set)
    owned: set[str] = field(default_factory=set)
    running: Counter = field(default_factory=Counter)
    answer_runs: Counter = field(default_factory=Counter)
    statuses: tuple[str, ...] = ()
    # Shared by both lanes: True for support, False for manual, oldest claim first.
    order: dict[str, list[bool]] = field(default_factory=dict)

    def record_order(self, marked_runs):
        """Reconstruct claim order each tick; creation times need not match start order."""
        for row in sorted(marked_runs, key=lambda r: r["current_run_id"] or 0):
            self.order.setdefault(row["assignee"], []).append(row["id"] in self.owned)

    def include(self, row, answer):
        """A mark survives disabled review dispatch, but cannot start a review then."""
        self.owned.add(row["id"])
        if answer:
            self.answers.add(row["id"])
        if row["status"] == "running":
            self.started(row)
        elif row["status"] in self.statuses and row["claim_lock"] is None:
            self.rows.append(row)

    def started(self, row):
        """Charge only successful starts."""
        self.running[row["assignee"]] += 1
        if row["id"] in self.answers:
            self.answer_runs[row["assignee"]] += 1

    def used(self, counts, limit, room):
        """An answer beyond both limits costs one slot, not two; fixes never cover total excess."""
        # Older claims occupy ordinary capacity first. Remove only the other lane's
        # overflow: subtracting all its runs would manufacture free profile slots.
        counts = Counter(counts)
        for who, owners in self.order.items():
            cap = limit(who)
            if cap is not None and counts[who] > cap:
                counts[who] -= owners[-(counts[who] - cap):].count(not self.support)
        profiles = over_limit(self.running, counts, limit)
        total = min(sum(self.answer_runs.values()), max(0, -(room or 0)))
        return profiles + max(0, total - over_limit(self.answer_runs, counts, limit))

    def admits(self, row, counts, limit, room):
        """Ordinary headroom is free. Reserve the last support bypass for an answer."""
        answer = row["id"] in self.answers
        full = room is not None and room <= 0
        if full and not answer:
            return False
        who = row["assignee"]
        cap = limit(who)
        if not full and (cap is None or counts.get(who, 0) < cap):
            return True
        reserve = int(self.support and not answer)
        return self.used(counts, limit, room) < self.maximum - reserve


def manual_lane(conn, maximum, support):
    """Exclude support-owned cards while sharing the tick's claim order."""
    lane = Lane(maximum, order=support.order)
    lane.rows = [row for row in _waiting(conn) if row["id"] not in support.owned]
    lane.running = running_urgent(conn, support.owned)
    return lane


def caps_line(conn, max_running: int, policy: Any, support=None) -> str:
    """Report only the slots belonging to Jack's lane."""
    if not max_running:
        return ""
    support = support or Lane(0)
    running = {row["assignee"]: int(row["n"]) for row in conn.execute(
        "SELECT assignee, COUNT(*) AS n FROM tasks WHERE status = 'running' AND assignee IS NOT NULL "
        "GROUP BY assignee")}
    lane = manual_lane(conn, max_running, support)
    used = lane.used(running, policy.limit, None)
    return (f"urgent lane  {used}/{max_running} past a profile limit; {len(lane.rows)} waiting, "
            f"{sum(lane.running.values())} running")


def dispatch(conn, lane, result, kwargs, room, previous):
    """Run either urgent queue through the normal claim, excluding earlier attempts."""
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli.kanban_db_dispatch_caps import FastLaneOutcome

    rows = [r for r in lane.rows if r["id"] not in previous.tried]
    if not rows:
        return FastLaneOutcome()
    pressure = previous.pressure if previous.pressure in ("critical", "elevated") else kbd._memory_pressure_level()
    slots = room()
    if slots is not None and kwargs["dry_run"]:
        slots -= len(result.fast_lane_spawned)
    counts = kwargs["per_profile_running"]
    policy = kwargs["per_profile_cap"]
    limit = policy.limit if policy is not None else (lambda _who: None)
    tried = set()
    for row in rows:
        if pressure == "critical" or (pressure == "elevated" and result.fast_lane_spawned):
            break
        who = row["assignee"]
        if not who or not lane.admits(row, counts, limit, slots):
            continue
        tried.add(row["id"])
        if kbd._dispatch_lane_task(conn, row, who, result, lane=row["status"], soft_hold_ok=True,
                                   **{**kwargs, "per_profile_cap": None}):
            if slots is not None:
                slots -= 1
            counts[who] = counts.get(who, 0) + 1
            lane.started(row)
            lane.order.setdefault(who, []).append(lane.support)
            result.fast_lane_spawned.append(row["id"])
    left = tuple(r["id"] for r in rows if r["id"] not in tried)
    return FastLaneOutcome(tried=frozenset(tried), pressure=pressure if pressure in ("critical", "elevated") else None,
                           first=left, urgent=frozenset(left))
