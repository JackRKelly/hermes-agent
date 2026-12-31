"""Opt-in support marks and the board-local queue they own."""
from __future__ import annotations

import logging
import re
from contextlib import nullcontext
from dataclasses import dataclass

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_urgent_lane as urgent

# Keep an inherited suffix out of the contact even when the named card is missing.
_ORIGIN = re.compile(
    r"^\[customer-origin\] (?:slack|email|gvoice|imessage|sms|linear|linkedin):[^:\s]+:[^:\s]+ "
    r"contact=([^\r\n]+?)\r?$", re.MULTILINE)
_PARENT = re.compile(r"(.+) \(inherited from (t_\w+)\)")
_MAX_FIXES = 2  # One incident can generate dozens of test and fix cards.


@dataclass(frozen=True)
class SupportSettings:
    """Authority and scope for the automatic rule, fixed at dispatcher startup."""

    max_running: int
    words: str
    source: str
    assignees: tuple[str, ...] = ("support-captain",)
    skip_created_by: tuple[str, ...] = ("customer-release-notify", "awaiting-reply")


def parse(raw) -> SupportSettings | None:
    """Fail closed if the operator hasn't supplied the same evidence as a hand mark."""
    from hermes_cli.kanban_db_dispatch import _positive_int
    if not isinstance(raw, dict) or not (slots := _positive_int(raw.get("max_running"))):
        return None
    words, source = raw.get("words"), raw.get("source")
    if not urgent.valid_evidence(words, source):
        logging.getLogger(__name__).warning("fast_lane.support disabled: requires words and four-part source")
        return None
    names = raw.get("assignees", SupportSettings.assignees)
    skip = raw.get("skip_created_by", SupportSettings.skip_created_by)
    if not all(isinstance(group, (list, tuple)) and all(isinstance(n, str) for n in group) for group in (names, skip)):
        logging.getLogger(__name__).warning("fast_lane.support disabled: expected lists of names")
        return None
    return SupportSettings(slots, words.strip(), source.strip(), tuple(names), tuple(skip))


def _classify(conn, row, settings):
    if row["created_by"] in settings.skip_created_by:
        return None
    if row["assignee"] in settings.assignees:
        return "answer"
    inherited = False
    for contact in _ORIGIN.findall(row["body"] or ""):
        if "(inherited from" in contact:
            parent = _PARENT.fullmatch(contact)
            if parent and parent[1].strip() and kb._task_status(conn, parent[2]) is not None:
                inherited = True
        elif contact.strip() and row["outside"]:
            return "answer"
    return "fix" if inherited else None


def _active(conn):
    from hermes_cli.kanban_db_dispatch_caps import OUTSIDE_FLEET
    return conn.execute(f"""
        SELECT t.*, t.rowid AS seq, {OUTSIDE_FLEET} AS outside, m.kind AS mark_kind, m.payload AS mark_data
        FROM tasks t LEFT JOIN task_events m ON m.id = (
            SELECT e.id FROM task_events e WHERE e.task_id=t.id AND e.kind IN ('{urgent.MARK}','{urgent.UNMARK}')
            ORDER BY e.id DESC LIMIT 1)
        WHERE t.status IN ('ready','review','running') ORDER BY t.created_at, t.rowid
    """)


def _select(conn, settings, tried, lane):
    """Count existing marks before filling vacancies, even if older cards just reopened."""

    candidates = []
    active_fixes = 0
    for row in _active(conn):
        answer = _classify(conn, row, settings)
        if row["mark_kind"] == urgent.MARK:
            automatic = kb._json_dict(row["mark_data"]).get("rule") == "support"
            if automatic or answer == "answer":
                active_fixes += answer != "answer"
                lane.include(row, answer == "answer")
        elif (answer and not row["mark_kind"] and row["status"] != "running"
              and row["claim_lock"] is None and row["id"] not in tried):
            candidates.append((row, answer == "answer"))
    new = []
    for row, answer in candidates:
        if not answer and active_fixes >= _MAX_FIXES:
            continue
        active_fixes += not answer
        new.append(row["id"])
        lane.include(row, answer)
    lane.rows.sort(key=lambda r: (r["id"] not in lane.answers, r["created_at"], r["seq"]))
    return new


def prepare(conn, settings, tried, *, dry_run):
    """Serialize choice and marking against hand marks, lifts and concurrent ticks, never spawns."""
    lane = urgent.Lane(settings.max_running, support=True, statuses=urgent._lane_status())
    with nullcontext() if dry_run else kb.write_txn(conn):
        new = _select(conn, settings, tried, lane)
        if not dry_run:
            for tid in new:
                urgent.append_mark(conn, tid, {"words": settings.words, "source": settings.source,
                                               "by": "support-rule", "rule": "support"})
    return lane
