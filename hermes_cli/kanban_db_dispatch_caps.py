"""Dispatcher concurrency caps: the tick's host/board spawn budget, per-profile running counts
and the opt-in fast lane.

The fast lane (``kanban.fast_lane``) exists for short, latency-bound cards such as reply drafts:
under the host caps (``max_in_progress``, ``max_in_progress_per_profile``) long builds hold every
slot for hours, and priority cannot help because builds already sit at the top of the priority
range. A fast-lane card is chosen by its ``created_by`` (who made it), never by priority, so a
high-priority build can never use the lane, and only when it was created outside the worker fleet,
so a worker cannot forge that name (:func:`_fast_lane_rows_sql`). Its own bound is
``max_running`` concurrent fast-lane runs on the board; memory pressure, profile existence, the
provider breaker, the respawn guard and claim semantics still apply because every spawn goes
through ``_dispatch_lane_task``.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Optional

_log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from hermes_cli.kanban_cpu_guard import CpuTick
    from hermes_cli.kanban_caps import ProfileCapPolicy
    from hermes_cli.kanban_support_lane import SupportSettings
    from hermes_cli.kanban_db_dispatch import DispatchResult, HeldByLimit
    from hermes_cli.kanban_remote_commands import _Places

# Used when ``kanban.fast_lane.max_running`` is absent or not a positive integer.
DEFAULT_FAST_LANE_MAX_RUNNING = 2


@dataclass(frozen=True)
class FastLaneSettings:
    """Parsed ``kanban.fast_lane``; built when any of the independent lanes is enabled."""

    created_by: tuple[str, ...]
    """``tasks.created_by`` values whose ready cards may spawn beyond the caps."""
    max_running: int
    """Concurrent ``running`` fast-lane cards allowed on the board."""
    reply_only: bool = False
    """Reserve these slots exclusively for stamped inbound drafts."""
    approved_sends: int = 0
    """Slots for cards whose send Jack approved (``fast_lane.approved_sends.max_running``); 0 = off."""
    urgent: int = 0
    """Slots past a profile's limit for cards Jack marked urgent (``fast_lane.urgent.max_running``); 0 = off."""
    support: Optional[SupportSettings] = None


def parse_fast_lane(raw: Any) -> Optional[FastLaneSettings]:
    """``kanban.fast_lane`` as settings, or ``None`` when absent, malformed or empty (feature off).

    ``created_by`` takes a list of names or one comma-separated string. ``approved_sends`` is its
    own lane and works with no ``created_by`` at all; so does ``urgent``.
    """
    if not isinstance(raw, dict):
        return None
    names = raw.get("created_by")
    if isinstance(names, str):
        names = names.split(",")
    created_by = tuple(dict.fromkeys(
        n.strip() for n in names if isinstance(n, str) and n.strip())) if isinstance(names, (list, tuple)) else ()
    from hermes_cli import kanban_db_dispatch as kbd
    sends = raw.get("approved_sends")
    approved = 0
    if isinstance(sends, dict):
        # A block without max_running means one slot; a present non-positive value is an explicit off,
        # because this lane spawns past the caps and must not turn on when an operator writes 0.
        approved = 1 if "max_running" not in sends else (kbd._positive_int(sends["max_running"]) or 0)
    urgent_raw = raw.get("urgent")
    # Same rule as approved_sends: a block without max_running is one slot, an explicit 0 is off.
    urgent = (1 if "max_running" not in urgent_raw else (kbd._positive_int(urgent_raw["max_running"]) or 0)
              ) if isinstance(urgent_raw, dict) else 0
    from hermes_cli.kanban_support_lane import parse
    support = parse(raw.get("support"))
    if not (created_by or approved or urgent or support):
        return None
    return FastLaneSettings(
        created_by=created_by, reply_only=raw.get("reply_only") is True, approved_sends=approved, urgent=urgent,
        max_running=kbd._positive_int(raw.get("max_running"), DEFAULT_FAST_LANE_MAX_RUNNING), support=support,
    )


def per_profile_state(
    conn: sqlite3.Connection, cap: ProfileCapPolicy,
) -> tuple[Optional[ProfileCapPolicy], dict[str, int]]:
    """``(cap, running per assignee)`` for ``kanban.max_in_progress_per_profile`` and its
    per-lane overrides ``kanban.max_in_progress_by_profile`` (#21582).

    A policy with no limit for any lane means no per-profile cap: ``None``, and no counts are read.
    The counts are read once per tick, before any spawn, and bumped in memory per spawn so later
    rows in the same tick see this tick's spawns.
    """
    if not cap.active:
        return None, {}
    running = {
        row["assignee"]: int(row["n"])
        for row in conn.execute(
            "SELECT assignee, COUNT(*) AS n FROM tasks "
            "WHERE status = 'running' AND assignee IS NOT NULL GROUP BY assignee"
        )
    }
    return cap, running


def held_for_profile(conn: sqlite3.Connection, task_id: str, assignee: str, result: DispatchResult, *,
                     dry_run: bool, per_profile_cap: Optional[ProfileCapPolicy],
                     per_profile_running: dict[str, int], soft_hold_ok: bool = False) -> bool:
    """Per-profile cap (one profile's local model / API quota / browser pool must not be overwhelmed
    by a fan-out even with global headroom), then the provider breaker, then operator provider holds
    (:mod:`hermes_cli.kanban_provider_holds`); records the hold.

    ``per_profile_cap`` is ``None`` when no lane has a limit, and for the fast lane, which spawns
    past the per-profile cap by design. ``soft_hold_ok`` (urgent cards) lets the rotator's soft
    pacing hold through, by the reply lane's rule; any other hold still stops the card.
    """
    from hermes_cli import kanban_db_provider_breaker as kbpb
    from hermes_cli import kanban_provider_holds as kbph

    current = per_profile_running.get(assignee, 0)
    limit = per_profile_cap.limit(assignee) if per_profile_cap is not None else None
    if limit is not None and current >= limit:
        result.skipped_per_profile_capped.append((task_id, assignee, current))
        return True
    if kbpb.paused(conn, assignee, note=not dry_run, task_id=task_id):  # no per-tick event: the breaker row says why
        result.respawn_guarded.append((task_id, "provider_paused"))
        return True
    if soft_hold_ok:
        from hermes_cli.kanban_reply_lane import capacity
        if capacity(conn, {"id": task_id, "assignee": assignee}):
            return False
    # Operator provider hold (Claude reserve for chat): fast-lane cards are card runs too, so it applies here.
    return kbph.held_for_card(conn, task_id, assignee, result, dry_run=dry_run)


def provider_reserved(conn: sqlite3.Connection, task_id: str, assignee: str) -> bool:
    """Read-only: is the card's effective provider under an operator hold (review-lane reservation)?"""
    from hermes_cli import kanban_provider_holds as kbph

    return kbph.is_reserved(conn, task_id, assignee)


def _fast_lane_rows_sql(settings: FastLaneSettings) -> str:
    """``WHERE`` clause (on ``tasks t``) for the cards the lane trusts; bind ``settings.created_by``.

    ``created_by`` is free text (``hermes kanban create --created-by``), so the creator name alone
    would let any worker forge a fast-lane card. A card is trusted only when its ``created`` event
    shows it was made outside the worker fleet: no ``creator_task_id`` (set by the CLI and the
    kanban tools inside a dispatched worker) and no ``worker_lineage`` (set for any create from a
    worker's process tree, see ``kanban_db_graph.created_in_worker_lineage``). A card with no
    readable ``created`` event is not trusted. The same clause bounds ``max_running``, so a forged
    card that the normal loop spawned never holds a fast-lane slot.
    """
    marks = ",".join("?" for _ in settings.created_by)
    return f"t.created_by IN ({marks}) AND {OUTSIDE_FLEET}"


# Shared with plain customer origins: a creator name alone is not provenance.
OUTSIDE_FLEET = (
    "EXISTS (SELECT 1 FROM task_events e "
    "WHERE e.task_id = t.id AND e.kind = 'created' AND json_valid(e.payload) "
    "AND json_extract(e.payload, '$.creator_task_id') IS NULL "
    "AND json_extract(e.payload, '$.worker_lineage') IS NULL)"
)


@dataclass(frozen=True)
class FastLaneOutcome:
    """What :func:`run_fast_lane` did this tick."""

    tried: frozenset[str] = frozenset()
    """Ids spawned or refused; the normal loop must skip them (already recorded)."""
    pressure: Optional[str] = None
    """The memory pressure level that limited the lane (``critical``/``elevated``), if any.

    Kept off ``result.memory_pressure`` on purpose: the tick's own cap check owns that field, and
    its later sample may disagree. :func:`budget_after_fast_lane` reads this lane-local copy so an
    elevated slot spent here still holds the normal lanes.
    """
    first: tuple[str, ...] = ()
    """Urgent cards, then approved sends, that missed a slot: the normal lanes try them in this order
    before other work."""
    urgent: frozenset[str] = frozenset()
    """The urgent cards in ``first``: the review reservation must not hold these back."""


def rows_after_fast_lane(rows: list, lane: FastLaneOutcome) -> list:
    """The normal loop's rows: drop what the lane tried, put cards that missed a slot first."""
    rows = [r for r in rows if r["id"] not in lane.tried]
    place = {tid: i for i, tid in enumerate(lane.first)}
    return sorted(rows, key=lambda r: place.get(r["id"], len(place)))  # stable: priority order otherwise


def run_fast_lane(
    conn: sqlite3.Connection,
    result: DispatchResult,
    settings: Optional[FastLaneSettings],
    lane_kwargs: dict[str, Any],
    max_spawn: Optional[int] = None,
    max_in_progress: Optional[int] = None,
) -> FastLaneOutcome:
    """Replies, approved sends, support, then manual urgency share one memory budget."""
    if settings is None:
        return FastLaneOutcome()
    outcome = _run_created_by_lane(conn, result, settings, lane_kwargs) if settings.created_by else FastLaneOutcome()
    if settings.approved_sends:
        from hermes_cli.kanban_approved_send_lane import dispatch
        sends = dispatch(conn, settings.approved_sends, result, lane_kwargs)
        outcome = FastLaneOutcome(tried=outcome.tried | sends.tried, pressure=outcome.pressure or sends.pressure,
                                  first=sends.first)
    if not (settings.support or settings.urgent):
        return outcome
    from hermes_cli import kanban_urgent_lane as urgent

    def room():
        return free_room(conn, max_spawn=max_spawn, max_in_progress=max_in_progress, board=lane_kwargs["board"])

    support = urgent.Lane(0)
    first = ()
    if settings.support:
        try:
            from hermes_cli.kanban_support_lane import prepare
            support = prepare(conn, settings.support, outcome.tried, dry_run=lane_kwargs["dry_run"])
            starts = urgent.dispatch(conn, support, result, lane_kwargs, room, outcome)
            first = starts.first
            outcome = _combine(outcome, starts)
        except Exception:  # health: allow BLE001 -- optional support acceleration cannot stop later lanes
            _log.exception("kanban dispatch: support lane failed; continuing")
    if settings.urgent:
        try:
            manual = urgent.manual_lane(conn, settings.urgent, support)
            starts = urgent.dispatch(conn, manual, result, lane_kwargs, room, outcome)
            outcome = _combine(outcome, starts, len(first))
        except Exception:  # health: allow BLE001 -- an opt-in speed-up must never stop normal dispatch for the board
            _log.exception("kanban dispatch: urgent lane failed; normal dispatch continues")
    return outcome


def _combine(earlier, lane, offset=0):
    # Support leftovers lead manual ones, both before any approved sends.
    order = earlier.first[:offset] + lane.first + earlier.first[offset:]
    return FastLaneOutcome(earlier.tried | lane.tried, lane.pressure or earlier.pressure,
                           tuple(dict.fromkeys(order)), earlier.urgent | lane.urgent)


def _run_created_by_lane(
    conn: sqlite3.Connection,
    result: DispatchResult,
    settings: FastLaneSettings,
    lane_kwargs: dict[str, Any],
) -> FastLaneOutcome:
    """Spawn ready fast-lane cards ahead of, and beyond, the normal caps.

    Runs before the cap check so a full host still admits a reply draft. Ignores
    ``max_in_progress``, ``max_spawn`` and ``max_in_progress_per_profile`` (passes no per-profile
    cap), and is bounded by ``settings.max_running`` running fast-lane cards on this board. Only
    cards created outside the worker fleet qualify (:func:`_fast_lane_rows_sql`). Critical memory
    pressure spawns nothing; elevated allows one spawn. Each spawn bumps
    ``lane_kwargs["per_profile_running"]`` so the normal loop counts it against the profile.

    Unassigned cards are not tried; the normal loop applies ``kanban.default_assignee`` to them.
    """
    from hermes_cli import kanban_db_dispatch as kbd

    trusted = _fast_lane_rows_sql(settings)
    if settings.reply_only:
        from hermes_cli.kanban_reply_lane import dispatch
        return dispatch(conn, settings, trusted, result, lane_kwargs)
    rows = conn.execute(
        "SELECT t.id, t.assignee FROM tasks t WHERE t.status = 'ready' AND t.claim_lock IS NULL "
        f"AND t.assignee IS NOT NULL AND t.assignee != '' AND {trusted} "
        "ORDER BY t.priority DESC, t.created_at ASC",
        settings.created_by,
    ).fetchall()
    if not rows:
        return FastLaneOutcome()
    running = int(conn.execute(
        f"SELECT COUNT(*) FROM tasks t WHERE t.status = 'running' AND {trusted}", settings.created_by,
    ).fetchone()[0])
    if running >= settings.max_running:
        return FastLaneOutcome()
    pressure = kbd._memory_pressure_level()
    if pressure == "critical":
        kbd._kb._log.warning(
            "kanban dispatch: memory pressure is critical; %d fast-lane card(s) wait", len(rows))
        return FastLaneOutcome(pressure=pressure)
    pressure_limit = 1 if pressure == "elevated" else None

    per_profile_running: dict[str, int] = lane_kwargs["per_profile_running"]
    kwargs = {**lane_kwargs, "per_profile_cap": None}
    tried: list[str] = []
    for row in rows:
        spawned = len(result.fast_lane_spawned)
        if running + spawned >= settings.max_running:
            break
        if pressure_limit is not None and spawned >= pressure_limit:
            break
        tried.append(row["id"])
        if kbd._dispatch_lane_task(conn, row, row["assignee"], result, lane="ready", **kwargs):
            result.fast_lane_spawned.append(row["id"])
            per_profile_running[row["assignee"]] = per_profile_running.get(row["assignee"], 0) + 1
    return FastLaneOutcome(tried=frozenset(tried), pressure=pressure if pressure_limit else None)


def budget_after_fast_lane(
    result: DispatchResult, spawn_budget: Optional[int], lane: FastLaneOutcome, *, dry_run: bool,
) -> Optional[int]:
    """The normal lanes' spawn budget once this tick's fast-lane spawns are counted.

    A real fast-lane spawn is already ``running`` in the DB when the caps are counted, so the
    budget needs no change; a ``dry_run`` spawn claims nothing, so it is subtracted here. Under
    elevated memory pressure the tick allows one new worker in total, so a fast-lane spawn uses it
    (the lane's own reading counts, in case the cap check's later sample disagrees).
    """
    spawned = len(result.fast_lane_spawned)
    if not spawned:
        return spawn_budget
    if lane.pressure == "elevated" or result.memory_pressure == "elevated":
        # The elevated-pressure slot is spent: a hold this tick is memory's, not a cap's.
        result.held_limit = "memory"
        return 0
    if dry_run and spawn_budget is not None:
        return max(spawn_budget - spawned, 0)
    return spawn_budget


def cap_rooms(
    conn: sqlite3.Connection, *, max_spawn: Optional[int], max_in_progress: Optional[int], board: Optional[str],
    measure_excess: bool = False,
) -> tuple[Optional[int], Optional[int]]:
    """Free room under ``(max_spawn, host max_in_progress)``; ``None`` = that cap is unset.

    ``max_spawn`` is a live per-board concurrency cap (running + this tick's spawns), not a
    per-tick budget: running tasks stay running until the worker makes a terminal board call or the
    TTL reclaims them. ``max_in_progress`` is HOST-level: running workers on every other board count
    against the same budget, else N boards multiply the cap by N. A full ``max_spawn`` skips the
    host read entirely.
    """
    from hermes_cli import kanban_db_dispatch as kbd

    if max_spawn is None and max_in_progress is None:
        return None, None
    running_count = kbd.count_running_tasks(conn)
    max_spawn_room = None if max_spawn is None else max_spawn - running_count
    host_room = None
    if (measure_excess or max_spawn_room is None or max_spawn_room > 0) and max_in_progress is not None:
        host_room = max_in_progress - (running_count + kbd.count_running_tasks_other_boards(board))
    return max_spawn_room, host_room


def free_room(conn: sqlite3.Connection, *, max_spawn: Optional[int], max_in_progress: Optional[int],
              board: Optional[str]) -> Optional[int]:
    """The tighter of the two totals' free room (``None`` = uncapped); what a lane that counts
    toward the totals may still start."""
    rooms = [r for r in cap_rooms(conn, max_spawn=max_spawn, max_in_progress=max_in_progress, board=board,
                                  measure_excess=True)
             if r is not None]
    return min(rooms) if rooms else None


def ready_reservation(conn, review_rows, spawn_budget, per_profile_cap, per_profile_running, places=None) -> Optional[int]:
    """The ready lane's share of ``spawn_budget``: one slot is held for a review row that can spawn."""
    from hermes_cli import kanban_db_dispatch as kbd

    if spawn_budget is not None and spawn_budget > 0 and kbd._any_spawnable_review(
        conn, review_rows, per_profile_cap=per_profile_cap, per_profile_running=per_profile_running, places=places,
    ):
        return max(spawn_budget - 1, 0)
    return spawn_budget


_LOGGED: dict[str, str] = {}


def log_places(result: DispatchResult, places: Optional[_Places], cap: Optional[int], *, held=False) -> DispatchResult:
    """Log changed per-machine counts on holds and conditional starts.

    Unchanged lines are skipped: a card that waits for half an hour would otherwise log every tick.
    """
    if places and (held or places.noted or result.held_cap or result.skipped_per_profile_capped):
        line = places.line(cap)
        if _LOGGED.get(places.path) != line:
            _LOGGED[places.path] = line
            _log.info('kanban dispatch: %s', line)
    return result


def remote_places(conn: sqlite3.Connection, board: str | None) -> Optional[_Places]:
    """Read this tick's placement estimate (None when remote commands are off)."""
    from hermes_cli.kanban_remote_commands import remote_places as read

    return read(conn, board)


def spawn_counter(task, policy, counts, places: Optional[_Places], remote_only):
    """Return a ``count(name)`` that adds a start to later rows' cap and placement estimates.

    Later rows in the tick must see simulated and fast-lane admissions; later ticks re-query the DB.
    """
    def count(name: str) -> None:
        if places:
            places.charge(task, name, remote_only)
        if policy is not None and name:
            counts[name] = counts.get(name, 0) + 1
    return count


def placement_caps(places, cap, counts):
    """Fast lanes need local AND total room; routine rows can use remote-only room."""
    if places and not places.limit and cap is not None and places.desk:
        # Without max_total, only completed desk placements leave the host count. Never give
        # command-only profiles extra starts: the row budget checks desk eligibility separately.
        return cap + places.desk_running, None
    if not places or not places.limit:
        return cap, cap
    for who, n in places.remote.items():
        if who in counts:
            counts[who] -= n
    local = cap + places.total - places.main if cap is not None else places.limit
    return min(local, places.limit), places.limit


class RowBudget:
    """Share host/memory slots across all rows but spend CPU slots only on routine starts."""

    def __init__(
        self, conn: sqlite3.Connection, board: str | None, rows: list[sqlite3.Row],
        fast: FastLaneOutcome, budget: int | None, cpu: CpuTick | None,
        per_profile_cap: ProfileCapPolicy | None, per_profile_running: dict[str, int],
        places: Optional[_Places], cap: Optional[int],
    ) -> None:
        from hermes_cli import kanban_db_dispatch as kbd

        self.total = budget
        self.fast = fast
        self.spawned = self.ready_spawned = 0
        reviews = [r for r in rows if r["status"] == "review"]
        if places:
            reviews = [r for r in reviews if not places.waiting(r['id'], r['assignee'], True)]
            if places.limit and cap is not None and places.main >= cap:
                reviews = [r for r in reviews if places.eligible(r)]
        self.ready = ready_reservation(conn, reviews, budget, per_profile_cap, per_profile_running, places)
        self.cpu = cpu
        self.places = places
        self.policy, self.running = per_profile_cap, per_profile_running
        self.cap = cap
        self.reserve = self.ready != budget
        self.remote_only = False
        self.routine = None
        self.exempt = set(fast.first)  # includes support, urgent and approved send leftovers
        if cpu is not None and rows and budget != 0:
            count = kbd.count_running_tasks(conn) + kbd.count_running_tasks_other_boards(board)
            self.routine = cpu.allowance(count)
            # The CPU start is not reserved for a review: the board's own order (priority) picks, or a
            # waiting review that starts elsewhere would leave the start to nobody. ``self.ready`` above
            # still reserves the host total's slot for a review.

    def held(self, row: sqlite3.Row, result: DispatchResult, *, dry_run=False) -> bool:
        """Respect the existing budget even for fast-lane spillover."""
        if self.places and self.places.waiting(row['id'], row['assignee'], dry_run):
            result.held_cap += 1
            return True
        ready = row["status"] == "ready"
        if ((self.total is not None and self.spawned >= self.total)
                or (ready and self.ready is not None and self.ready_spawned >= self.ready
                    and row["id"] not in self.fast.urgent)):
            result.held_cap += int(ready)
            if self.places:  # Legacy held_cap excludes reviews.
                self.places.noted = True
            return True
        if self._local_hold(row, result):
            return True
        if (self.cpu is not None and not self.remote_only and row["id"] not in self.exempt
                and self.routine == 0):
            result.held_limit = "cpu"
            result.held_cap += 1
            self.cpu.held += 1
            return True
        return False

    def _local_hold(self, row, result):
        self.remote_only = False
        if not self.places:
            return False
        # Keep the review slot in the main Mac's places too; urgent rows may use it, as elsewhere.
        reserve = self.reserve and row['status'] == 'ready' and row['id'] not in self.fast.urgent
        full = self.cap is not None and self.places.main + reserve >= self.cap
        who = row['assignee']
        if not self.places.limit and self.places.desk and self.cap is not None:
            full = self.places.total - self.places.desk_running + reserve >= self.cap
            if full:
                self.remote_only = who in self.places.desk and self.places.eligible(row)
                if not self.remote_only:
                    result.held_limit = 'host'
                    result.held_cap += int(row['status'] == 'ready')
                return not self.remote_only
        limit = self.policy.limit(who) if self.policy and who else None
        capped = limit is not None and self.running.get(who, 0) >= limit
        # A CPU hold (#172) may also send a routine start to another machine, with or without max_total.
        conditional = self.cpu is not None and row['id'] not in self.exempt
        if conditional or (self.places.limit and (full or capped)):
            self.remote_only = self.places.eligible(row)
        if self.places.limit and full and not self.remote_only:
            self.places.noted = True
            result.held_limit = 'host'
            result.held_cap += int(row['status'] == 'ready')
            return True
        return False

    def started(self, row: sqlite3.Row, assignee: str | None = None) -> None:
        """Refusals and failed claims never consume a start."""
        self.spawned += 1
        self.ready_spawned += int(row["status"] == "ready")
        if row['status'] == 'review':
            self.reserve = False
        if self.cpu is not None and self.remote_only:
            self.cpu.remote += 1
        elif self.cpu is not None and row["id"] not in self.exempt:
            self.routine = 0
            self.cpu.spent = True


def mark_remote_only(conn, claimed, required: bool, places) -> None:
    """Commit before spawn: failure follows the existing pre-spawn failure path."""
    if required:
        from hermes_cli import kanban_db as kb
        with kb.write_txn(conn):
            marker: dict[str, Any] = {'cause': 'capacity' if places.limit else 'cpu'}
            marker.update(places.marker(claimed.id, claimed.assignee))
            kb._append_event(conn, claimed.id, 'remote_only', marker, run_id=claimed.current_run_id)


def tick_spawn_budget(
    conn: sqlite3.Connection,
    result: DispatchResult,
    *,
    max_spawn: Optional[int],
    max_in_progress: Optional[int],
    board: Optional[str],
) -> tuple[bool, Optional[int]]:
    """``(may_spawn, spawn_budget)`` for this tick; ``budget None`` = uncapped.

    ``max_spawn`` is a live per-board concurrency cap (running + this tick's
    spawns), not a per-tick budget — a per-tick reading would grow concurrency
    by N every tick. ``max_in_progress`` is a HOST-level cap: running workers on
    every other board count against the same budget, else N boards multiply the
    cap by N — exactly the fan-out the memory-derived default exists to prevent.

    Records the tightest limit on ``result.held_limit`` when one bounds the budget (the CLI's
    held-back reporting attributes a hold to it). A tie goes to memory: critical pressure spawns
    nothing even uncapped, and elevated pressure's ceiling of one beats a cap that left room for
    exactly one (raising ``--max`` or passing ``--ignore-caps`` would buy the same single worker).
    A ``max_spawn``/host tie keeps ``max_spawn``, which ``--ignore-caps`` cannot lift — so naming
    the tightest limit never points at a flag that would not help.
    """
    from hermes_cli import kanban_db_dispatch as kbd

    # Counted before the pressure check too, which needs it to tell a full cap from a pure memory
    # stop on a critical tick. ``max_spawn`` wins a both-full tie (``--ignore-caps`` cannot lift it).
    max_spawn_room, host_room = cap_rooms(conn, max_spawn=max_spawn, max_in_progress=max_in_progress, board=board)
    full_cap: Optional[HeldByLimit] = None
    if max_spawn_room is not None and max_spawn_room <= 0:
        full_cap = "max_spawn"
    elif host_room is not None and host_room <= 0:
        full_cap = "host"

    # Sampled before the caps, so a full cap under critical pressure is still attributed to
    # memory: that pass would spawn nothing even with the caps lifted, and naming the cap would
    # point at a flag that cannot help (#70 review finding F3).
    pressure = kbd._memory_pressure_level()
    if pressure == "critical":
        result.memory_pressure = pressure
        kbd._kb._log.warning(
            "kanban dispatch: system memory pressure is critical; "
            "spawning no new workers this tick (deferred, not dropped)"
        )
        result.held_limit = "memory"
        result.cap_full_under_critical = full_cap is not None
        return False, None

    if full_cap is not None:
        result.held_limit = full_cap
        return False, None

    # The ready and review lanes consume from the same budget.
    spawn_budget: Optional[int] = None
    if max_spawn_room is not None:
        spawn_budget = max_spawn_room
        result.held_limit = "max_spawn"

    if host_room is not None:
        if spawn_budget is None or spawn_budget > host_room:
            spawn_budget = host_room
            result.held_limit = "host"

    # Memory-pressure guard, continued: a static cap can't see the host's actual state.
    # Elevated -> at most one new worker. Reclaim/promotion already ran, so bookkeeping
    # stays live; deferred tasks wait for a later tick. "unknown" imposes no restriction.
    if pressure == "elevated":
        result.memory_pressure = pressure
        if spawn_budget is None or spawn_budget > 1:
            kbd._kb._log.warning(
                "kanban dispatch: system memory pressure is elevated; "
                "limiting to at most 1 new worker this tick"
            )
            spawn_budget = 1
        # Memory's ceiling of one binds even when a cap already left room for exactly one
        # worker: ``--ignore-caps`` cannot lift it, so the hold must not be tagged "host".
        result.held_limit = "memory"
    return True, spawn_budget


def lane_held(conn, task_id, assignee, result, lane, dry_run, per_profile_cap, per_profile_running, disk,
              soft_hold_ok=False, places=None):
    """Physical safety guards apply to every lane. Only bounded replies bypass soft throttles."""
    from hermes_cli import kanban_db_dispatch as kbd
    reply = lane == 'reply'
    if places and per_profile_cap is None and places.waiting(task_id, assignee, dry_run):
        result.held_cap += 1
        return True
    if not reply and held_for_profile(conn, task_id, assignee, result, dry_run=dry_run,
                                per_profile_cap=per_profile_cap, per_profile_running=per_profile_running,
                                soft_hold_ok=soft_hold_ok):
        return True
    if kbd._kbdg.hold_card(conn, task_id, assignee, result, disk, dry_run=dry_run):
        return True
    # Reply and send are dispatch routes, not stored statuses. Park from the same lane we checked.
    guard_lane = 'ready' if reply or lane == 'send' else lane
    guard_reason = kbd.check_respawn_guard(conn, task_id, lane=guard_lane)
    # A raw PR link in an approved send's text must not hold the send back (as for a reply).
    if guard_reason is not None and not ((reply or lane == 'send') and guard_reason == 'active_pr'):
        result.respawn_guarded.append((task_id, guard_reason))
        if not dry_run:
            kbd._kbrc.record_guarded(conn, task_id, guard_reason, lane=guard_lane)
        return True
    if not reply and not kbd._kbpb.take_probe(conn, assignee, task_id, dry_run=dry_run):
        result.respawn_guarded.append((task_id, "provider_paused"))
        return True

    return False
