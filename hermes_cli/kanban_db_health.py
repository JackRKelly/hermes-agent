"""Dispatch health snapshot (schema 1) for ``hermes kanban health --json`` and the assistant autopilot.

The lock-holding dispatcher writes ``<db stem>.health.json`` beside ``kanban.db`` atomically at the
end of every tick (:func:`write_snapshot`); ``hermes kanban health`` re-reads the live breaker,
idle and failure-rate sections from the board and takes the ``dispatch`` section (the only part
that needs a tick's in-memory result) from that file. Field names are a contract consumed outside
this repo: change them only together with the consumer.

``bad_ticks`` counts consecutive ticks that had spawnable ready work and spawned nothing; it is
carried from the previous snapshot so it survives a per-tick ``hermes kanban dispatch`` process.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Optional

if TYPE_CHECKING:
    from hermes_cli.kanban_db_dispatch import DispatchResult

SCHEMA = 1
FAILURE_WINDOW_SECONDS = 3600
CLOSED_VISIBLE_SECONDS = 3600
HELD_BACK_KEYS = ("cap", "per_profile_cap", "active_pr", "provider_paused", "rate_limit_cooldown",
                  "blocker_auth", "other")
_FAILED_OUTCOMES = frozenset({"crashed", "timed_out", "spawn_failed", "gave_up", "stale"})


def describe_suppression(results: Iterable[Optional[DispatchResult]]) -> str:
    """One line naming why the tick(s) held ready work back, or ``""``.

    ``active_pr=1, recent_success=2, rate_limited=1, skipped_locked=1,
    memory_pressure=critical`` — the respawn-guard reasons counted per task
    plus the tick-level holds. Feeds the "dispatcher stuck" warnings of the
    CLI daemon and the embedded gateway dispatcher, which otherwise report a
    bare zero-spawn count while ``hermes kanban tail`` is the only place the
    guard reason is written (#111910).
    """
    counts: dict[str, int] = {}
    pressure: Optional[str] = None
    for res in results:
        if res is None:
            continue
        for _task_id, reason in res.respawn_guarded:
            counts[reason] = counts.get(reason, 0) + 1
        if res.rate_limited:
            counts["rate_limited"] = counts.get("rate_limited", 0) + len(res.rate_limited)
        if res.skipped_locked:
            counts["skipped_locked"] = counts.get("skipped_locked", 0) + 1
        if res.held_limit == "cpu" and res.held_cap:
            counts["cpu_pressure"] = counts.get("cpu_pressure", 0) + res.held_cap
        if res.memory_pressure:
            pressure = res.memory_pressure
    parts = [f"{k}={v}" for k, v in sorted(counts.items())]
    if pressure:
        parts.append(f"memory_pressure={pressure}")
    return ", ".join(parts)


def snapshot_path(db_path: Path) -> Path:
    return Path(db_path).with_name(f"{Path(db_path).stem}.health.json")


def read_snapshot(db_path: Path) -> Optional[dict]:
    try:
        doc = json.loads(snapshot_path(db_path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) and doc.get("schema") == SCHEMA else None


def providers_section(conn: sqlite3.Connection, now: int) -> list[dict]:
    from hermes_cli import kanban_db_provider_breaker as kbpb
    window = kbpb.settings().window_seconds
    out = []
    for rec in kbpb.all_breakers(conn):
        closed = rec["state"] == "closed"
        if closed and (not rec.get("closed_at") or now - int(rec["closed_at"]) > CLOSED_VISIBLE_SECONDS):
            continue
        if not rec.get("trip_id"):
            continue  # failures booked, never tripped: nothing to report
        out.append({
            "provider": rec["provider"], "state": rec["state"], "reason": rec.get("reason") or "quota",
            "message": rec.get("message") or "", "reset_at": rec.get("reset_at"),
            "opened_at": int(rec.get("opened_at") or 0), "trip_id": rec["trip_id"],
            "failures_window": sum(1 for f in rec["failures"] if isinstance(f, list) and f and f[0] >= now - window),
            "profiles": list(rec["profiles"]),
            "next_probe_at": None if closed else rec.get("next_probe_at"),
        })
    return out


def failure_rate_section(conn: sqlite3.Connection, now: int) -> list[dict]:
    from hermes_cli import kanban_db as kb
    since = now - FAILURE_WINDOW_SECONDS
    rows: dict[str, dict] = {}
    for r in conn.execute("SELECT profile, outcome, metadata, ended_at FROM task_runs "
                          "WHERE ended_at IS NOT NULL AND ended_at >= ?", (since,)):
        ended = kb._to_epoch(r["ended_at"])
        if ended is None or ended < since or not r["profile"]:
            continue
        row = rows.setdefault(r["profile"], {"profile": r["profile"], "window_seconds": FAILURE_WINDOW_SECONDS,
                                             "runs": 0, "failed": 0, "rate_limited": 0, "auth": 0})
        row["runs"] += 1
        outcome = r["outcome"] or ""
        row["failed"] += outcome in _FAILED_OUTCOMES
        row["rate_limited"] += outcome == "rate_limited"
        row["auth"] += bool(kb._json_dict(r["metadata"]).get("terminal_provider"))
    return [rows[k] for k in sorted(rows)]


def _ready_spawnable(conn: sqlite3.Connection) -> int:
    from hermes_cli import kanban_db_dispatch as kbd
    if kbd._kbpause.read(conn):  # paused on purpose: no stuck-dispatcher count
        return 0
    rows = conn.execute("SELECT DISTINCT assignee FROM tasks WHERE status = 'ready' AND claim_lock IS NULL "
                        "AND assignee IS NOT NULL AND assignee != ''").fetchall()
    profile_exists = kbd._profile_exists_fn()
    ok = {r["assignee"] for r in rows if profile_exists is None or profile_exists(r["assignee"])}
    if not ok:
        return 0
    marks = ",".join("?" for _ in ok)
    return int(conn.execute(f"SELECT COUNT(*) FROM tasks WHERE status = 'ready' AND claim_lock IS NULL "
                            f"AND assignee IN ({marks})", tuple(ok)).fetchone()[0])


def dispatch_section(conn: sqlite3.Connection, result: Any, previous: Optional[dict], now: int) -> dict:
    prev = (previous or {}).get("dispatch") or {}
    held = dict.fromkeys(HELD_BACK_KEYS, 0)
    # A pure critical-memory stop writes 0, the value schema-1 consumers saw before #70; a tick
    # whose cap was full anyway (``cap_full_under_critical``) was a cap hold too, so it keeps the
    # count — the assistant autopilot's "full lane" check reads this field as "cap" and must still
    # see a genuinely full lane. The cap/max_spawn/memory split lands with that consumer
    # (#69 finding 8; #70 review F4/arm a).
    critical = getattr(result, "memory_pressure", None) == "critical"
    held["cap"] = 0 if critical and not getattr(result, "cap_full_under_critical", False) else int(
        getattr(result, "held_cap", 0) or 0)
    held["per_profile_cap"] = len(getattr(result, "skipped_per_profile_capped", []) or [])
    for _task_id, reason in getattr(result, "respawn_guarded", []) or []:
        held[reason if reason in held else "other"] += 1
    ready = _ready_spawnable(conn)
    spawned = bool(getattr(result, "spawned", None))
    return {
        "ready_spawnable": ready,
        "bad_ticks": int(prev.get("bad_ticks") or 0) + 1 if ready and not spawned else 0,
        "last_spawn_at": now if spawned else prev.get("last_spawn_at"),
        "held_back": held,
        # Spawns this tick that went past the caps through kanban.fast_lane.
        "fast_lane_spawned": len(getattr(result, "fast_lane_spawned", []) or []),
    }


def build(conn: sqlite3.Connection, *, dispatch: dict, now: Optional[int] = None) -> dict:
    from hermes_cli import kanban_db_idle as kbi
    from hermes_cli.kanban_pause import summary
    now = int(time.time()) if now is None else int(now)
    paused = summary(conn)
    if paused:  # the last tick may predate the pause: a held board is not a stuck one
        dispatch = {**dispatch, "bad_ticks": 0}
    return {
        "schema": SCHEMA, "generated_at": now,
        "providers": providers_section(conn, now),
        "dispatch": dispatch,
        "idle": kbi.recent_idle(conn, since=now - FAILURE_WINDOW_SECONDS),
        "failure_rate": failure_rate_section(conn, now),
        "paused": paused,  # None when the board runs
    }


def write_snapshot(conn: sqlite3.Connection, result: Any, db_path: Path, now: Optional[int] = None) -> dict:
    """Build this tick's snapshot and replace the file atomically; returns it."""
    from utils import atomic_json_write
    now = int(time.time()) if now is None else int(now)
    doc = build(conn, dispatch=dispatch_section(conn, result, read_snapshot(db_path), now), now=now)
    try:
        atomic_json_write(snapshot_path(db_path), doc)
    except OSError:
        from hermes_cli import kanban_db as kb
        kb._log.warning("kanban health: could not write %s", snapshot_path(db_path), exc_info=True)
    return doc


def live_health(conn: sqlite3.Connection, db_path: Path) -> dict:
    """``hermes kanban health``: live board sections plus the last tick's ``dispatch`` section."""
    previous = read_snapshot(db_path) or {}
    dispatch = previous.get("dispatch") or {"ready_spawnable": _ready_spawnable(conn), "bad_ticks": 0,
                                            "last_spawn_at": None, "held_back": dict.fromkeys(HELD_BACK_KEYS, 0),
                                            "fast_lane_spawned": 0}
    return build(conn, dispatch=dispatch)
