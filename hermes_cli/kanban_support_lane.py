"""Opt-in support marks and the board-local queue they own."""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_urgent_lane as urgent

# Match customer_followup.read_origin's conversation formats, including team-less
# Slack stamps. Only the final component is the message id.
_ORIGIN = re.compile(
    r"[ \t]*\[customer-origin\][ \t]+(?:"
    r"slack:(?:[TE][A-Z0-9]+:)?[CDG][A-Z0-9]+(?::\d+\.\d+)?"
    r"|email:(?:work|personal):[^:\s]+|gvoice:[^:\s]+:[^:\s]+"
    r"|(?:imessage|sms):[^:\s]+(?::[^:\s]+)*|(?:linear|linkedin):[^:\s]+"
    r"):[^:\s]+[ \t]+contact=(.+)")
_PARENT = re.compile(r"(.+)[ \t]\(inherited from (t_[a-zA-Z0-9]+)\)")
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


def _contacts(body):
    """Pasted examples are not provenance, even if their closing fence is missing."""
    fence = ""
    for line in body.splitlines():
        marker = re.match(r"[ \t]*(`{3,}|~{3,})", line)
        if fence:
            if marker and marker[1].startswith(fence) and not line[marker.end():].strip():
                fence = ""
        elif marker:
            fence = marker[1]
        elif match := _ORIGIN.fullmatch(line):
            yield match[1].rstrip()


def _classify(row, settings):
    if row["created_by"] in settings.skip_created_by:
        return False, set()
    if row["assignee"] in settings.assignees:
        return True, set()
    parents = set()
    for contact in _contacts(row["body"] or ""):
        if "(inherited from" in contact:
            parent = _PARENT.fullmatch(contact)
            if parent and parent[1].strip() and "(inherited from" not in parent[1]:
                parents.add(parent[2])
        elif contact.strip() and row["outside"]:
            return True, set()
    return False, parents


def _active(conn):
    from hermes_cli.kanban_db_dispatch_caps import OUTSIDE_FLEET
    return conn.execute(f"""
        SELECT t.*, t.rowid AS seq, {OUTSIDE_FLEET} AS outside, m.kind AS mark_kind, m.payload AS mark_data
        FROM tasks t LEFT JOIN task_events m ON m.id = (
            SELECT e.id FROM task_events e WHERE e.task_id=t.id AND e.kind IN ('{urgent.MARK}','{urgent.UNMARK}')
            ORDER BY e.id DESC LIMIT 1)
        WHERE t.status IN ('ready','review','running') ORDER BY t.created_at, t.rowid
    """)


def _select(conn, settings, tried):
    """Count existing marks before filling vacancies, even if older cards just reopened."""

    lane = urgent.Lane(settings.max_running, support=True, statuses=urgent._lane_status())
    candidates = []
    active_fixes = 0
    marked_runs = []
    for row in _active(conn):
        answer, parents = _classify(row, settings)
        if row["mark_kind"] == urgent.MARK:
            automatic = kb._json_dict(row["mark_data"]).get("rule") == "support"
            if row["status"] == "running":
                marked_runs.append(row)
            if automatic or answer:
                active_fixes += not answer
                lane.include(row, answer)
        elif ((answer or parents) and not row["mark_kind"] and row["status"] != "running"
              and row["claim_lock"] is None and row["id"] not in tried):
            candidates.append((row, answer, parents))
    lane.record_order(marked_runs)
    return lane, _fill(conn, lane, candidates, active_fixes)


def _fill(conn, lane, candidates, active_fixes):
    # One board-local lookup even for a large fan-out, without SQLite's variable limit.
    ids = {tid for _, _, parents in candidates for tid in parents}
    existing = {r[0] for r in conn.execute(
        "SELECT id FROM tasks WHERE status != 'archived' AND id IN (SELECT value FROM json_each(?))",
        (json.dumps(list(ids)),)
    )} if ids else set()
    new = []
    for row, answer, parents in candidates:
        if not answer and (active_fixes >= _MAX_FIXES or not parents.intersection(existing)):
            continue
        active_fixes += not answer
        new.append(row["id"])
        lane.include(row, answer)
    lane.rows.sort(key=lambda r: (r["id"] not in lane.answers, r["created_at"], r["seq"]))
    return new


def prepare(conn, settings, tried, *, dry_run):
    """Serialize choice and marking against hand marks, lifts and concurrent ticks, never spawns."""
    lane, new = _select(conn, settings, tried)
    if dry_run or not new:
        return lane
    with kb.write_txn(conn):
        lane, new = _select(conn, settings, tried)
        for tid in new:
            urgent.append_mark(conn, tid, {"words": settings.words, "source": settings.source,
                                           "by": "support-rule", "rule": "support"})
    return lane
