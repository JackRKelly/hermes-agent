"""Run cap: park a card that keeps burning real runs (2026-11-28 usage cut; cards looped 50-95 runs).

``check_respawn_guard`` returns ``"run_cap"`` when :func:`hit` holds, and the dispatch pass then
parks the card ``needs_input`` (:func:`record_guarded`) instead of skipping it silently every tick.
"""

from __future__ import annotations

import sqlite3

# Not real runs: quota bounces, spawn refusals and reclaims.
UNCOUNTED = ("rate_limited", "spawn_failed", "reclaimed")
# The cap's own park (``record_guarded`` -> ``block_task``) books a zero-length ``blocked`` run whose
# summary carries this reason; counting it would keep every released card at the cap forever. The
# autopilot's untagged pass re-parks an owner-less park as ``[captain:untagged] <reason>``, booking a
# second such row, so the marker is matched anywhere in the summary, never only as a prefix. Only a
# synthesized row counts as the cap's park: it carries neither a ``claim_lock`` nor a ``claimed``
# event (a board import nulls every run's lock, so the event is the key that survives it); a real
# claimed run whose block reason merely quotes the text still counts.
TAG = "[run-cap]"


def hit(conn: sqlite3.Connection, task_id: str, now: int) -> bool:
    """True when the card ran ``HERMES_KANBAN_MAX_RUNS_PER_DAY`` (12) real runs in 24 h or
    ``HERMES_KANBAN_MAX_RUNS_PER_CARD`` (40) in total, both counted from its newest ``run_cap_reset``
    event when that is later. Quota bounces, spawn refusals, reclaims and the cap's own synthesized
    parks are not real runs: a synthesized park is a ``blocked`` row with no claim lock and no
    ``claimed`` event. 0 turns a cap off."""
    from hermes_cli import kanban_db as _kb

    per_day = _kb._env_int("HERMES_KANBAN_MAX_RUNS_PER_DAY", 12)
    per_card = _kb._env_int("HERMES_KANBAN_MAX_RUNS_PER_CARD", 40)
    if per_day <= 0 and per_card <= 0:
        return False
    # A reset is normally an epoch int (``strftime('%s','now')`` under the column's INTEGER affinity),
    # but a hand-written one can be ISO-8601 text: parse every stamp, never compare the raw value.
    reset = max((_kb._to_epoch(r[0]) or 0 for r in conn.execute(
        "SELECT created_at FROM task_events WHERE task_id = ? AND kind = 'run_cap_reset'", (task_id,))), default=0)
    skip = ",".join("?" * len(UNCOUNTED))
    # The marker exclusion holds only for the cap's own synthesized parks: no ``claim_lock`` AND no
    # ``claimed`` event. The two keys cover each other: a board import
    # (``kanban_transfer._scrub_local_state``) nulls every run's lock, while the event survives it;
    # and a run a worker really claimed keeps its lock after it ends (``_end_run``), so a block
    # reason merely quoting ``[run-cap]`` spends a run like any other.
    sql = (f"SELECT COUNT(*) FROM task_runs r WHERE r.task_id = ? AND r.started_at >= ? "
           f"AND COALESCE(r.outcome, '') NOT IN ({skip}) "
           f"AND NOT (r.outcome = 'blocked' AND r.claim_lock IS NULL "
           f"AND COALESCE(r.summary, '') LIKE ? "
           f"AND NOT EXISTS (SELECT 1 FROM task_events e WHERE e.run_id = r.id "
           f"AND e.kind = 'claimed'))")
    counted = (*UNCOUNTED, f"%{TAG}%")
    if per_day > 0 and conn.execute(sql, (task_id, max(now - 86400, reset), *counted)).fetchone()[0] >= per_day:
        return True
    return per_card > 0 and conn.execute(sql, (task_id, reset, *counted)).fetchone()[0] >= per_card


def record_guarded(conn: sqlite3.Connection, task_id: str, guard_reason: str) -> None:
    """The ``respawn_guarded`` event, so ``hermes kanban tail`` shows why the task looks stuck; a
    run-cap hold also parks the card visibly for Jack instead of skipping it silently every tick."""
    from hermes_cli import kanban_db as _kb

    with _kb.write_txn(conn):
        _kb._append_event(conn, task_id, "respawn_guarded", {"reason": guard_reason})
    if guard_reason == "run_cap":
        # ``allow_review``: this dispatcher park is the one caller that may move a review card
        # (t_78892195 otherwise got a guard event per tick with no reviewer ever spawning). Every
        # public caller keeps the running/ready guard -- see ``block_task``.
        _kb.block_task(conn, task_id, kind="needs_input", actor="dispatcher", allow_review=True, reason=(
            f"{TAG} Too many runs without finishing (12 in 24 h or 40 total). Look at why it loops, "
            "then unblock it. To give it 40 more runs, add a run_cap_reset event: sqlite3 ~/.hermes/kanban.db "
            f"\"insert into task_events(task_id,kind,created_at) values('{task_id}','run_cap_reset',strftime('%s','now'))\""))
