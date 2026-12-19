"""Provider holds: an operator-side "no NEW card runs on this provider" switch for the kanban dispatcher.

Why: on Dec 14 every Claude login hit its limit and Captain chat went down with every profile, because
card runs had burned most of the window. ``claude-rotate-watch`` (assistant repo) writes a hold on the
Claude provider once only the last login has room and it is at 80% or more, so the dispatcher stops
starting Claude card runs and the remaining quota stays for chat.

Contract: ``<root Hermes home>/state/provider-holds.json``::

    {"holds": {"<provider>": {"reason": "...", "since": 1797300000, "until": null, "set_by": "..."}}}

A hold is active when its provider key is present and ``until`` is null or later than now. A missing,
unreadable or malformed file, and any single malformed record (non-object, bad ``until`` or ``since``), means
no hold for it (fail open: a broken file must never stop the board), logged once per change.
A record may carry ``"exempt": ["<task id>", ...]``: those cards run through the hold (the rotator names the urgent
ones, since kanban priority is no urgency signal). A bad ``exempt`` never drops the hold: a non-list ``exempt``
exempts nobody, non-string entries are ignored while the valid ids still run, the hold always applies to everyone
else, and it is logged once ("exempt ignored, hold kept") like the other bad shapes. Unlike the
provider breaker (which reacts to a dead provider and pauses every profile on it), a hold is checked against the card's EFFECTIVE provider, so a card leased to another provider keeps
spawning. A held card is left untouched in ``ready``: no failure counter, no block, no status change.
Running cards, chat sessions and cron never consult this module.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from hermes_cli.kanban_db_dispatch import DispatchResult

log = logging.getLogger(__name__)

# Reason string counted in ``result.respawn_guarded``; health maps it to ``held_back.other`` (its schema-1 keys are a fixed contract).
HELD_REASON = "provider_reserved"
_EVENT_KIND = "provider_reserved"
# SQLite binds integers as signed 64-bit; a larger ``since`` raises OverflowError at bind time.
_MAX_SINCE = 2**63 - 1

# Last problem logged per file, so a persistently broken file warns once per change, not once per tick.
_last_logged: dict[str, str] = {}


def holds_path() -> Path:
    """The ROOT home's file: the rotator writes one file for every profile, never a profile copy."""
    from hermes_constants import get_default_hermes_root
    return get_default_hermes_root() / "state" / "provider-holds.json"


def _note_once(path: Path, problem: str) -> None:
    if _last_logged.get(str(path)) != problem:
        _last_logged[str(path)] = problem
        if problem:
            log.warning("kanban provider holds (%s): %s", path, problem)


def active_holds(now: Optional[int] = None) -> dict[str, dict[str, Any]]:
    """Active holds keyed by provider; ``{}`` on any file problem. Never raises."""
    path = holds_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        _note_once(path, "")
        return {}
    except OSError as exc:
        _note_once(path, f"unreadable: {exc}")
        return {}
    try:
        holds = json.loads(raw)["holds"]
        if not isinstance(holds, dict):
            raise TypeError("holds is not an object")
    except (ValueError, KeyError, TypeError) as exc:
        _note_once(path, f"malformed: {exc!r}")
        return {}
    now = int(time.time()) if now is None else int(now)
    active: dict[str, dict[str, Any]] = {}
    problems: list[str] = []
    for provider, rec in holds.items():
        hold, problem = _validate(rec, now)
        if problem:
            problems.append(f"{provider!r}: {problem}")
        if hold is not None:  # a bad ``exempt`` reports a problem AND keeps the (unexempted) hold
            active[str(provider)] = hold
    # One log line per distinct set of bad records, so a persistently bad record warns once, not per tick.
    _note_once(path, "; ".join(sorted(problems)))
    return active


def _validate(rec: Any, now: int) -> tuple[Optional[dict[str, Any]], str]:
    """``(active hold, "")``, ``(None, "")`` for an expired hold, ``(None, problem)`` for a bad record, or
    ``(active hold, problem)`` when only ``exempt`` is malformed.

    Every field is untrusted input: ``since`` is bound into a SQL query and ``reason``/``set_by`` into an
    event payload, so a bad shape must drop THAT hold (fail open) and never reach the dispatch tick.
    """
    if not isinstance(rec, dict):
        return None, "record is not an object (hold ignored)"
    until, since = rec.get("until"), rec.get("since")
    if isinstance(until, bool) or not (until is None or isinstance(until, (int, float))):
        return None, "until is not a number or null (hold ignored)"
    if since is not None and (isinstance(since, bool) or not isinstance(since, int) or not 0 <= since <= _MAX_SINCE):
        return None, "since is not null or a 64-bit non-negative integer (hold ignored)"
    if not (until is None or until > now):
        return None, ""
    # ``exempt`` fails closed to "no exemptions": a malformed list must never let a card through by accident.
    raw_exempt, problem = rec.get("exempt"), ""
    exempt = [t for t in raw_exempt if isinstance(t, str)] if isinstance(raw_exempt, list) else []
    if raw_exempt is not None and (not isinstance(raw_exempt, list) or len(exempt) != len(raw_exempt)):
        problem = "exempt is not a list of task id strings (exempt ignored, hold kept)"
    # Text fields are display-only: coerce so a list or dict cannot leak into the event payload.
    return {
        "reason": rec["reason"] if isinstance(rec.get("reason"), str) else "",
        "since": since, "until": until,
        "set_by": rec["set_by"] if isinstance(rec.get("set_by"), str) else "",
        **({"exhausted": True} if rec.get("exhausted") is True else {}),
        "exempt": exempt,
    }, problem


def hold_for_card(conn: sqlite3.Connection, task_id: str, assignee: str) -> Optional[dict[str, Any]]:
    """The active hold on the card's effective provider, else ``None``.

    The effective provider is the card's ``provider_override`` when set, else the assignee profile's
    ``model.provider``: a card leased to another provider (a builder card on ``openai-codex``) must keep
    spawning while Claude is held, and a card forced onto the held provider is held whoever owns it.
    Returns ``None`` for a card named in the hold's ``exempt`` list: it runs through the hold.
    """
    holds = active_holds()
    if not holds:
        return None
    hold = _hold_on_provider(conn, holds, task_id, assignee)
    # The rotator names urgent cards here; they run through the hold like an unheld provider's cards.
    return None if hold is not None and task_id in hold["exempt"] else hold


def _hold_on_provider(conn: sqlite3.Connection, holds: dict[str, dict[str, Any]], task_id: str,
                      assignee: str) -> Optional[dict[str, Any]]:
    """The active hold on the card's effective provider, exemptions not applied (see ``hold_for_card``)."""
    from hermes_cli import kanban_db_provider_breaker as kbpb
    row = conn.execute(
        "SELECT model_override, provider_override FROM tasks WHERE id = ?", (task_id,)).fetchone()
    override = ""
    if row is not None and row["model_override"]:
        # The dispatcher's backstop clears an override the policy refuses before the worker starts, so
        # such an override never decides the provider that actually runs: judge the card without it.
        from hermes_cli import kanban_override_policy as kbop
        if kbop.check_override(assignee, row["model_override"], row["provider_override"]) is None:
            override = (row["provider_override"] or "").strip()
    return holds.get(override or kbpb.provider_for_profile(assignee))


def is_reserved(conn: sqlite3.Connection, task_id: str, assignee: str) -> bool:
    """Read-only twin of :func:`held_for_card` for the review-lane reservation."""
    return hold_for_card(conn, task_id, assignee) is not None


def held_for_card(conn: sqlite3.Connection, task_id: str, assignee: str, result: DispatchResult, *,
                  dry_run: bool) -> bool:
    """True when the card must not spawn because its provider is held; records the hold.

    The reason lands in ``result.respawn_guarded`` every tick (that is what health counts), but the card's
    own timeline gets ONE ``provider_reserved`` event per hold ``since``, not one row per tick.
    """
    hold = hold_for_card(conn, task_id, assignee)
    if hold is None:
        return False
    result.respawn_guarded.append((task_id, HELD_REASON))
    if not dry_run:
        _record_once(conn, task_id, hold)
    return True


def _record_once(conn: sqlite3.Connection, task_id: str, hold: dict[str, Any]) -> None:
    from hermes_cli import kanban_db as kb
    since = hold.get("since")
    with kb.write_txn(conn):
        seen = conn.execute(
            "SELECT 1 FROM task_events WHERE task_id = ? AND kind = ? AND json_valid(payload) "
            "AND json_extract(payload, '$.since') IS ? LIMIT 1", (task_id, _EVENT_KIND, since),
        ).fetchone()
        if seen is None:
            kb._append_event(conn, task_id, _EVENT_KIND, {
                "reason": str(hold.get("reason") or "")[:300], "since": since,
                "set_by": str(hold.get("set_by") or "")[:80],
            })
