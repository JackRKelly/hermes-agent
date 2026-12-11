"""Which GitHub PRs cited in a card's comments are the card's OWN, for the ``active_pr`` respawn guard.

Comments routinely cite other cards' PRs (a hold request, a merge gate, a follow-up), so a raw
PR URL is not evidence that this card's worker opened a PR. Ownership is first mention: a PR is
foreign when another card's comment cites it strictly before this card's earliest comment that
does. Only comments count (bodies can be rewritten, their times are not evidence). Every doubt —
same-second tie, unreadable time — keeps the PR owned, so the duplicate-PR guard fails closed.

Jack-park envelope comments (``is_envelope``: the ``[action-item:v1]`` park, Jack's decision
records, merge-gate evidence, native park echoes) cite PRs only for Jack to read, so they count
on neither side of ownership; a builder that opened a PR still has its own plain PR comment.
"""

from __future__ import annotations

import re
import sqlite3

PR_URL_RE = re.compile(r"https?://github\.com/([^/\s]+)/([^/\s]+)/pull/(\d+)", re.IGNORECASE)

# A Jack-park envelope: a comment written to carry a PR link to Jack or to record his answer, never
# evidence that this card opened the PR. The optional prefix covers the native CLI echoes. Anything
# else (``BLOCKED: [captain:...]``, any other tag, an unknown ``[action-item:v2]``) still counts.
ENVELOPE_RE = re.compile(
    r"\A\s*(?:(?:BLOCKED|UNBLOCK|CHANGES REQUESTED): ?)?\["
    r"(?:action-item:v1\]|jack-(?:approved|rejected|done|answer):|action-(?:done|failed):|not-ready\]"
    r"|merge-gate\]|autopilot\]|awaiting-approval:|needs-jack:|decision[\]:])")


def is_envelope(body: str) -> bool:
    """True when ``body`` is a Jack-park envelope comment (see ``ENVELOPE_RE``)."""
    return ENVELOPE_RE.match(body) is not None


def _pr_keys(body: str) -> set[tuple[str, str, int]]:
    return {(owner.lower(), repo.lower(), int(num)) for owner, repo, num in PR_URL_RE.findall(body)}


def _mention_times(conn: sqlite3.Connection, task_id: str, key: tuple[str, str, int], *, own: bool):
    """Parsed times (None if unreadable) of comments citing ``key`` on (``own``) or off this card."""
    from hermes_cli import kanban_db as _kb

    sql = f"SELECT created_at, body FROM task_comments WHERE task_id {'=' if own else '!='} ? AND body LIKE ?"
    for created_at, body in conn.execute(sql, (task_id, f"%/pull/{key[2]}%")):
        text = _kb._lossy_text(body) or ""
        if key in _pr_keys(text) and not is_envelope(text):
            yield _kb._to_epoch(created_at)


def _is_foreign(conn: sqlite3.Connection, task_id: str, key: tuple[str, str, int]) -> bool:
    own = list(_mention_times(conn, task_id, key, own=True))
    if not own or None in own:
        return False
    first = min(own)
    return any(t is not None and t < first for t in _mention_times(conn, task_id, key, own=False))


def cites_own_pr(conn: sqlite3.Connection, task_id: str, body: str) -> bool:
    """True when ``body`` cites at least one PR this card owns (see module docstring)."""
    if is_envelope(body):
        return False
    return any(not _is_foreign(conn, task_id, key) for key in _pr_keys(body))
