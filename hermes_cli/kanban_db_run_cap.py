"""Run cap: park a card that keeps burning real runs (2026-11-28 usage cut; cards looped 50-95 runs).

``check_respawn_guard`` returns ``"run_cap"`` when :func:`hit` holds, and the dispatch pass then
parks the card ``needs_input`` (:func:`record_guarded`) instead of skipping it silently every tick.
"""

from __future__ import annotations

import sqlite3

# Not real runs: quota bounces, spawn refusals and reclaims.
UNCOUNTED = ("rate_limited", "spawn_failed", "reclaimed")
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


def hit(conn: sqlite3.Connection, task_id: str, now: int) -> bool:
    """True when the card ran ``per_day`` claimed runs in 24 h or ``per_card`` in total (see
    :func:`limits`), both counted from its newest ``run_cap_reset`` event when that is later. Only a
    run a worker claimed counts; quota bounces, spawn refusals and reclaims among them do not. Every
    other row is synthesized by a transition on an unclaimed card (the cap's own park, an Action Items
    park, a ``scheduled`` park, a review handoff, an executor completion, an autopilot re-tag) and
    never counts. 0 turns a cap off."""
    from hermes_cli import kanban_db as _kb

    per_day, per_card = limits()
    if per_day <= 0 and per_card <= 0:
        return False
    # A reset is normally an epoch int (``strftime('%s','now')`` under the column's INTEGER affinity),
    # but a hand-written one can be ISO-8601 text: parse every stamp, never compare the raw value.
    reset = max((_kb._to_epoch(r[0]) or 0 for r in conn.execute(
        "SELECT created_at FROM task_events WHERE task_id = ? AND kind = 'run_cap_reset'", (task_id,))), default=0)
    skip = ",".join("?" * len(UNCOUNTED))
    # A claimed run is one with a ``claim_lock`` OR a ``claimed`` event (``_claim_and_open_run`` writes
    # both); a synthesized row (``_synthesize_ended_run``) has neither. Each key covers the other's
    # blind spot, so both must stay:
    # - the event: a board import (``kanban_transfer._scrub_local_state``) nulls every run's lock,
    #   while the ``claimed`` event survives it;
    # - the lock: ``gc_events`` deletes a done or archived card's events after 30 days (the default
    #   retention), while its runs keep their lock (``_end_run`` never clears it), so a card reopened
    #   after that still counts the runs it really spent.
    sql = (f"SELECT COUNT(*) FROM task_runs r WHERE r.task_id = ? AND r.started_at >= ? "
           f"AND COALESCE(r.outcome, '') NOT IN ({skip}) "
           f"AND (r.claim_lock IS NOT NULL OR EXISTS (SELECT 1 FROM task_events e "
           f"WHERE e.run_id = r.id AND e.kind = 'claimed'))")
    if per_day > 0 and conn.execute(sql, (task_id, max(now - 86400, reset), *UNCOUNTED)).fetchone()[0] >= per_day:
        return True
    return per_card > 0 and conn.execute(sql, (task_id, reset, *UNCOUNTED)).fetchone()[0] >= per_card


def park_reason() -> str:
    """The ``needs_input`` reason of a run-cap park, naming the configured caps. Plain words only: it
    shows in Action Items and Captain triage, so no local path and no raw SQL (the reset statement
    lives in the Kanban docs' event reference, under ``run_cap_reset``)."""
    per_day, per_card = limits()
    caps = " or ".join(part for part in (
        f"{per_day} runs in 24 h" if per_day > 0 else "",
        f"{per_card} runs in total" if per_card > 0 else "") if part)
    return (f"{TAG} Too many runs without finishing: this card reached its run cap ({caps}). Look at why it loops and fix that first. Then give it a "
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
