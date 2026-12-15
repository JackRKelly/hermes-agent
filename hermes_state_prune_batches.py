"""Batched delete behind ``SessionDB.prune_sessions``.

``SessionDB._execute_write`` holds the store's Python ``_lock`` for the whole callback. A prune that
deleted every selected session in ONE callback therefore blocked every other writer of the store,
the gateway's event-loop thread included (``commit_local_session`` admitting a Kanban run), for as
long as the SQLite deletes took: 32.7 s on the 10 GB builder store, long enough to drop Slack
Socket Mode. The delete now runs in small committed batches, each in its own ``_execute_write``,
with a pause between them in which waiting writers take the lock (a ``threading.Lock`` is not fair:
a bare release/acquire lets this thread re-take it before the waiter wakes).
"""
from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Optional

from hermes_state_common import _SQL_IN_CHUNK, _id_chunks, _placeholders, emit_session_deleted

logger = logging.getLogger(__name__)

# Message text one batch may delete (a lineage or a single session larger than this goes alone).
# Chosen from the measurement in the PR body: the delete cost is dominated by the message rows and
# their two FTS indexes, so bytes of text bound a lock hold far better than a session count.
PRUNE_BATCH_BYTES = 1 << 20
# Sessions per batch regardless of size: empty sessions weigh 0 bytes but still cost row deletes.
PRUNE_BATCH_MAX_IDS = _SQL_IN_CHUNK
# Pause after a batch, as a multiple of how long that batch took (lock wait + hold + commit): long
# enough for every waiting writer to take the lock, short enough not to stretch a large prune.
PRUNE_PAUSE_RATIO = 0.25

# Seams for tests (a fake clock / recorded pause instead of real waiting).
_clock = time.monotonic
_pause = time.sleep


class SessionPruneBatchError(RuntimeError):
    """A prune batch failed; the batches before it stay committed (``deleted`` of them)."""

    def __init__(self, deleted: int, total: int, cause: BaseException):
        super().__init__(
            f"prune failed after deleting {deleted} of {total} selected session(s): "
            f"{type(cause).__name__}: {cause}")
        self.deleted = deleted


def _lineage_units(db, session_ids: list[str]) -> list[list[str]]:
    """Group *session_ids* into units that must be deleted together: a compression chain (parent
    and its continuation) and a local reset conversation (``retire_prunable`` keeps a conversation
    only whole). A unit's ids are sorted; units come out ordered by their first id."""
    from hermes_state_maintenance import _CONTINUATION_EDGE_SQL
    from hermes_state_mutation_retirement import _local_conversations

    root = {sid: sid for sid in session_ids}

    def find(sid: str) -> str:
        while root[sid] != sid:
            root[sid] = root[root[sid]]
            sid = root[sid]
        return sid

    def union(a: str, b: str) -> None:
        if a in root and b in root:
            root[find(a)] = find(b)

    with db._read_ctx() as conn:
        for chunk in _id_chunks(session_ids):
            for child, parent in conn.execute(
                    "SELECT c.id, p.id FROM sessions c JOIN sessions p ON p.id = c.parent_session_id "
                    f"WHERE {_CONTINUATION_EDGE_SQL} AND c.id IN ({_placeholders(chunk)})", chunk):
                union(child, parent)
        members, _ = _local_conversations(conn, session_ids)
    for sid in session_ids:
        for other in members.get(sid, ()):
            union(sid, other)
    units: dict[str, list[str]] = {}
    for sid in session_ids:
        units.setdefault(find(sid), []).append(sid)
    return sorted((sorted(unit) for unit in units.values()), key=lambda unit: unit[0])


def _message_bytes(db, session_ids: list[str]) -> dict[str, int]:
    """Bytes of message text per session (read-only). The ``CAST`` makes SQLite take the byte
    length from the record header; ``LENGTH`` of a text column counts characters, which reads
    every overflow page (10x slower on the builder store)."""
    sizes: dict[str, int] = {}
    with db._read_ctx() as conn:
        for chunk in _id_chunks(session_ids):
            for sid, size in conn.execute(
                    "SELECT session_id, SUM(LENGTH(CAST(content AS BLOB))) FROM messages "
                    f"WHERE session_id IN ({_placeholders(chunk)}) GROUP BY session_id", chunk):
                sizes[sid] = int(size or 0)
    return sizes


def plan_prune_batches(db, session_ids: list[str]) -> list[list[list[str]]]:
    """Split *session_ids* into delete batches bounded by message bytes and ids. A batch is a list
    of lineage units (:func:`_lineage_units`): a unit is never split, and one larger than the
    bounds becomes its own batch. The units stay grouped so the batch can re-check each one."""
    sizes = _message_bytes(db, session_ids)
    batches: list[list[list[str]]] = []
    batch: list[list[str]] = []
    batch_bytes = batch_ids = 0
    for unit in _lineage_units(db, session_ids):
        unit_bytes = sum(sizes.get(sid, 0) for sid in unit)
        if batch and (batch_bytes + unit_bytes > PRUNE_BATCH_BYTES
                      or batch_ids + len(unit) > PRUNE_BATCH_MAX_IDS):
            batches.append(batch)
            batch, batch_bytes, batch_ids = [], 0, 0
        batch.append(unit)
        batch_bytes += unit_bytes
        batch_ids += len(unit)
    if batch:
        batches.append(batch)
    return batches


def _units_still_prunable(db, conn, units: list[list[str]], *, exclude_active_write_guards: bool,
                          exclude_pinned: bool) -> list[str]:
    """The ids of the *units* still safe to delete, re-read under the write lock.

    The select ran before this batch's turn (minutes earlier on a big prune), so a concurrent
    writer can have reopened a session, pinned a chat or started a turn on it since. A unit is
    all-or-nothing: when ANY surviving member fails the check the whole unit stays, because
    deleting a compression ancestor without its reopened tip cuts the start off a chat in use, and
    deleting part of a chat the user just pinned is not what the filter selected. Members already
    gone (deleted by someone else) do not count against their unit."""
    from hermes_state_maintenance import _CONTINUATION_EDGE_SQL
    ids = [sid for unit in units for sid in unit]
    present: set[str] = set()
    ok: set[str] = set()  # ended and (unless the filter opted in to pinned rows) not pinned
    # Reverse the selection's pinned-tail walk: seek only this row's compression
    # ancestors, including those outside the batch. UNION stops malformed cycles.
    pin_clause = f"""AND COALESCE(s.pinned, 0) = 0 AND NOT EXISTS (
        WITH RECURSIVE ancestors(id) AS (
            SELECT s.id
            UNION
            SELECT p.id FROM ancestors a JOIN sessions c ON c.id = a.id
            JOIN sessions p ON p.id = c.parent_session_id WHERE {_CONTINUATION_EDGE_SQL}
        ) SELECT 1 FROM ancestors a JOIN sessions p ON p.id = a.id WHERE p.pinned = 1
    )""" if exclude_pinned else ""
    for chunk in _id_chunks(ids):
        ph = _placeholders(chunk)
        present.update(row[0] for row in conn.execute(f"SELECT id FROM sessions WHERE id IN ({ph})", chunk))
        ok.update(row[0] for row in conn.execute(
            f"SELECT s.id FROM sessions s WHERE s.ended_at IS NOT NULL {pin_clause} AND s.id IN ({ph})", chunk))
    guarded = db._guarded_ids(conn, ok) if exclude_active_write_guards else set()
    # A compression continuation created after the select (a tip reopened, used and compressed)
    # is not in any planned unit; deleting its parent would orphan it, so that unit stays whole.
    unit_of = {sid: unit for unit in units for sid in unit}
    outside: set[str] = set()
    for chunk in _id_chunks(ids):
        for child, parent in conn.execute(
                f"SELECT c.id, p.id FROM sessions c JOIN sessions p ON p.id = c.parent_session_id "
                f"WHERE {_CONTINUATION_EDGE_SQL} AND p.id IN ({_placeholders(chunk)})", chunk):
            if child not in unit_of[parent]:
                outside.add(parent)
    keep: list[str] = []
    for unit in units:
        members = [sid for sid in unit if sid in present]
        if all(sid in ok and sid not in guarded and sid not in outside for sid in members):
            keep.extend(members)
    return keep


def _delete_batch(db, units: list[list[str]], *, exclude_active_write_guards: bool,
                  exclude_pinned: bool) -> list[str]:
    """One committed batch: re-check, fence and delete. Returns the ids actually removed."""
    from hermes_state_mutation_retirement import retire_prunable

    def _do(conn) -> list[str]:
        # The whole select filter is not re-run (it rescans the lineage graph, too slow under the
        # lock for every batch); re-check only what a concurrent writer can change.
        keep = _units_still_prunable(db, conn, units, exclude_active_write_guards=exclude_active_write_guards,
                                     exclude_pinned=exclude_pinned)
        removable = retire_prunable(conn, sorted(keep), by_owner=True)
        for chunk in _id_chunks(removable):
            ph = _placeholders(chunk)
            conn.execute(f"UPDATE sessions SET parent_session_id = NULL WHERE parent_session_id IN ({ph})", chunk)
            conn.execute(f"DELETE FROM messages WHERE session_id IN ({ph})", chunk)
            conn.execute(f"DELETE FROM sessions WHERE id IN ({ph})", chunk)
        return removable

    return db._execute_write(_do)


def prune_in_batches(db, where: str, where_params: list, *, exclude_active_write_guards: bool,
                     exclude_pinned: bool, sessions_dir: Optional[Path], deleted_ids: Optional[list]) -> int:
    """Delete the sessions *where* selects, one committed batch at a time; returns how many went.

    Per batch, right after its commit: ``on_session_delete``, transcript files and *deleted_ids*,
    so a failure in batch N leaves 1..N-1 committed AND announced (the owning gateway retires the
    routes of exactly the rows that are gone). Once at the end, in ``finally``: the unreferenced
    system prompts and the retired-media sweep, which scan whole tables and would otherwise add
    their cost to every batch's lock hold."""
    from hermes_state_mutation_retirement import prune_retired_tombstones
    selected = [row[0] for row in db._read_all(f"SELECT s.id FROM sessions s WHERE {where}", where_params)]
    deleted = 0
    batches = plan_prune_batches(db, selected)
    try:
        # Every prune pass also reclaims expired deletion tombstones. Its own write, never the
        # first batch's: it scans every terminal admission/worker row (0.4 s warm, 1.8 s cold on
        # the builder store) and that added to batch 1's delete made it the longest hold of the run.
        started = _clock()
        db._execute_write(prune_retired_tombstones)
        _pause((_clock() - started) * PRUNE_PAUSE_RATIO)
        for index, batch in enumerate(batches):
            started = _clock()
            try:
                removed = _delete_batch(db, batch, exclude_active_write_guards=exclude_active_write_guards,
                                        exclude_pinned=exclude_pinned)
            except Exception as exc:
                if not deleted:
                    raise
                raise SessionPruneBatchError(deleted, len(selected), exc) from exc
            if removed:
                deleted += len(removed)
                emit_session_deleted(db, removed, reason="prune", sessions_dir=sessions_dir)
                for sid in removed:
                    db._remove_session_files(sessions_dir, sid)
                if deleted_ids is not None:
                    deleted_ids.extend(removed)
            if index + 1 < len(batches):
                _pause((_clock() - started) * PRUNE_PAUSE_RATIO)
    finally:
        if deleted:
            db._execute_write(db._delete_unreferenced_system_prompts)
        from hermes_state_media import collect_retired_media
        collect_retired_media(db)
    return deleted
