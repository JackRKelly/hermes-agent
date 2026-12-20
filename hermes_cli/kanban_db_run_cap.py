"""Run cap: park a card that keeps burning real runs (2026-11-28 usage cut; cards looped 50-95 runs).

``check_respawn_guard`` returns ``"run_cap"`` when :func:`hit` holds, and the dispatch pass then
parks the card ``needs_input`` (:func:`record_guarded`) instead of skipping it silently every tick.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator

# Not real runs: quota bounces, spawn refusals and reclaims.
UNCOUNTED = ("rate_limited", "spawn_failed", "reclaimed")
# A review approval uses the same completion transition as other finished work.
PROGRESS = ("review_requested", "changes_requested", "completed")
# Renewals of one wait in a row that stay free of the daily cap; the next one counts again.
FREE_RENEWALS = 6
# Only the structured target survives a renewed wait; timers and notes can change.
_WAIT = re.compile(
    r"WAKE_WHEN=(?:ci:[\w.-]+/[\w.-]+#\d+@[0-9a-f]{40}|run:[\w.-]+/[\w.-]+/\d+)(?=\s|$)"
)
# The park's owner tag: Captain triage owns a capped card, so the autopilot's untagged pass never
# re-parks it as ``[captain:untagged] <reason>``. The count never reads this text: the park's own row
# is synthesized (no claim, see :func:`hit`), so it is skipped whatever tag it carries.
TAG = "[captain:run-cap]"


def limits() -> tuple[int, int]:
    """``(per_day, per_card)``: ``HERMES_KANBAN_MAX_RUNS_PER_DAY`` (12) and
    ``HERMES_KANBAN_MAX_RUNS_PER_CARD`` (40); 0 or less turns that cap off."""
    from hermes_cli import kanban_db as _kb

    return (_kb._env_int("HERMES_KANBAN_MAX_RUNS_PER_DAY", 12),
            _kb._env_int("HERMES_KANBAN_MAX_RUNS_PER_CARD", 40))


def _attempts(conn: sqlite3.Connection, task_id: str, reset: int) -> Iterator[tuple[int, bool]]:
    """Yield ``(start, counts_daily)`` of claimed attempts. Unknown outcomes count, including NULL.

    Every yielded attempt counts toward the total, so a review ping-pong or an endless run of
    renewed waits still pauses there. ``counts_daily`` is False for progress outcomes and for the
    first ``FREE_RENEWALS`` renewals of one wait in a row."""
    skip = ",".join("?" * len(UNCOUNTED))
    # Claim events survive imports that scrub locks; locks survive event retention.
    # Synthesized transitions (including the cap's own park) have neither.
    rows = conn.execute(
        "SELECT r.started_at, r.outcome, CASE WHEN r.outcome = 'scheduled' THEN r.summary END "
        "FROM task_runs r WHERE r.task_id = ? AND r.started_at >= ? "
        f"AND COALESCE(r.outcome, '') NOT IN ({skip}) "
        "AND (r.claim_lock IS NOT NULL OR EXISTS (SELECT 1 FROM task_events e "
        "WHERE e.run_id = r.id AND e.kind = 'claimed')) ORDER BY r.started_at, r.id",
        (task_id, reset, *UNCOUNTED),
    )
    previous = None
    streak = 0
    for started, outcome, reason in rows:
        # A wake (including a steer) that just renews the same wait did no work, but only the
        # first FREE_RENEWALS in a row are free: a check that never finishes must still pause.
        # A new head or workflow run can represent another failed fix, so charge it.
        marker = _WAIT.match(reason) if reason else None
        target = marker.group() if marker else None
        streak = streak + 1 if target is not None and target == previous else 0
        previous = target
        free_renewal = 0 < streak <= FREE_RENEWALS
        yield started, outcome not in PROGRESS and not free_renewal


def hit(conn: sqlite3.Connection, task_id: str, now: int) -> bool:
    """Apply both limits to attempts since the newest reset. The daily cap skips handoffs,
    verdicts, completions and the first ``FREE_RENEWALS`` renewals of one wait; the total counts
    every attempt."""
    from hermes_cli import kanban_db as _kb

    per_day, per_card = limits()
    if per_day <= 0 and per_card <= 0:
        return False
    # A reset is normally an epoch int (``strftime('%s','now')`` under the column's INTEGER affinity),
    # but a hand-written one can be ISO-8601 text: parse every stamp, never compare the raw value.
    reset = max((_kb._to_epoch(r[0]) or 0 for r in conn.execute(
        "SELECT created_at FROM task_events WHERE task_id = ? AND kind = 'run_cap_reset'", (task_id,))), default=0)
    # Classify before applying the daily window: a wait may have started yesterday.
    daily = 0
    for total, (started, counts_daily) in enumerate(_attempts(conn, task_id, reset), 1):
        if counts_daily and started >= now - 86400:
            daily += 1
        if 0 < per_day <= daily or 0 < per_card <= total:
            return True
    return False


def park_reason() -> str:
    """The ``needs_input`` reason of a run-cap park, naming the configured caps. Plain words only: it
    shows in Action Items and Captain triage, so no local path and no raw SQL (the reset statement
    lives in the Kanban docs' event reference, under ``run_cap_reset``)."""
    per_day, per_card = limits()
    caps = " or ".join(part for part in (
        f"{per_day} runs in 24 h" if per_day > 0 else "",
        f"{per_card} runs in total" if per_card > 0 else "") if part)
    return (f"{TAG} Too many runs without finishing: this card reached its run cap ({caps}). "
            "The daily count skipped handoffs, verdicts, completions and up to "
            f"{FREE_RENEWALS} renewals in a row of the same wait; the total counted every run. "
            "Look at why it loops and fix that first. Then give it a "
            "fresh budget with a run_cap_reset event (it restarts both counts; see run_cap_reset in the "
            "Kanban docs' event reference) and unblock it; an unblock without a reset parks it again.")


def record_guarded(conn: sqlite3.Connection, task_id: str, guard_reason: str, *, lane: str = "ready") -> None:
    """The ``respawn_guarded`` event, so ``hermes kanban tail`` shows why the task looks stuck; a
    run-cap hold also parks the card visibly for Jack instead of skipping it silently every tick.
    ``lane`` is the lane the guard judged: the park moves the card only while it is still there, so a
    card claimed in between (a manual ``hermes kanban claim``) keeps its live run."""
    from hermes_cli import kanban_db as _kb

    with _kb.write_txn(conn):
        _kb._append_event(conn, task_id, "respawn_guarded", {"reason": guard_reason})
    if guard_reason == "run_cap":
        # ``allow_review``: this dispatcher park is the one caller that may move a review card
        # (t_78892195 otherwise got a guard event per tick with no reviewer ever spawning). Every
        # public caller keeps the running/ready guard -- see ``block_task``.
        _kb.block_task(conn, task_id, kind="needs_input", actor="dispatcher", allow_review=True,
                       from_lane=lane, reason=park_reason())
