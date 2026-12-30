"""Board reads must not spill sort files to the SSD, and board diagnostics must not need heartbeat rows."""
from __future__ import annotations

import ctypes
import json
import sys
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_diagnostics as kd

_TEMP_STORE_MEMORY = 2


@pytest.fixture
def board(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_HOME"):
        monkeypatch.delenv(var, raising=False)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    return home


def test_kanban_connection_keeps_sorts_in_memory(board) -> None:
    """Both the first open (init path) and the cached fast path set temp_store=MEMORY."""
    for _ in range(2):
        conn = kbc.connect()
        try:
            assert conn.execute("PRAGMA temp_store").fetchone()[0] == _TEMP_STORE_MEMORY
        finally:
            conn.close()


def _device_bytes_written() -> int:
    buf = (ctypes.c_uint64 * 128)()
    ctypes.CDLL("/usr/lib/libproc.dylib").proc_pid_rusage(__import__("os").getpid(), 4, ctypes.byref(buf))
    return buf[19]


@pytest.mark.platforms("macos")
def test_large_sort_writes_no_temp_file(board) -> None:
    """A sort bigger than the page cache spills to a temp file under the default store; not on the kanban connection.

    Compared against a plain sqlite3 connection with the default temp store so the test proves the spill is real
    (otherwise a quiet host could pass for the wrong reason)."""
    import sqlite3

    path = kb.kanban_db_path()
    with kbc.connect() as seed:
        seed.execute("BEGIN")
        seed.executemany(
            "INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, 'x', ?, ?)",
            [(f"t{i % 50}", "p" * 200, i) for i in range(40_000)],
        )
        seed.execute("COMMIT")
        seed.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def sort_cost(conn: sqlite3.Connection) -> int:
        conn.execute("PRAGMA cache_size=100")
        before = _device_bytes_written()
        rows = conn.execute("SELECT * FROM task_events ORDER BY payload, created_at DESC").fetchall()
        assert len(rows) == 40_000
        return _device_bytes_written() - before

    control = sqlite3.connect(path)
    try:
        spilled = sort_cost(control)
    finally:
        control.close()
    conn = kbc.connect()
    try:
        kept = sort_cost(conn)
    finally:
        conn.close()
    assert spilled > 4_000_000, f"control sort did not spill ({spilled} bytes); the test proves nothing"
    assert kept < 1_000_000, f"kanban connection wrote {kept} bytes for a sort (control {spilled})"


def _seed_board_with_every_event_kind(conn) -> list[str]:
    """One card per rule scenario, each buried under heartbeats and other kinds no rule reads."""
    now = int(time.time())
    ids: list[str] = []

    def card(title: str, status: str, **cols) -> str:
        tid = kb.create_task(conn, title=title, assignee="builder")
        sets = ", ".join(f"{k} = ?" for k in ("status", *cols))
        conn.execute(f"UPDATE tasks SET {sets} WHERE id = ?", (status, *cols.values(), tid))
        ids.append(tid)
        return tid

    def event(tid: str, kind: str, payload=None, age: int = 0) -> None:
        conn.execute(
            "INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, ?, ?, ?)",
            (tid, kind, json.dumps(payload) if payload is not None else None, now - age),
        )

    stale_block = card("stale block", "blocked")
    event(stale_block, "blocked", {"reason": "need input"}, age=3 * 86400)
    cycler = card("cycler", "ready", assignee="builder")
    for _ in range(4):
        event(cycler, "blocked", {"reason": "x"}, age=600)
        event(cycler, "unblocked", None, age=600)
    event(cycler, "blocked", {"reason": "x"}, age=600)
    event(cycler, "unblocked", None, age=600)
    event(cycler, "blocked", {"reason": "x"}, age=600)
    ready_old = card("stranded", "ready", created_at=now - 7200)
    conn.execute("DELETE FROM task_events WHERE task_id = ?", (ready_old,))  # drop the fresh ``created`` row
    event(ready_old, "promoted", None, age=7200)
    hallu = card("hallucinated", "blocked")
    event(hallu, "completion_blocked_hallucination", {"phantom_cards": ["t_dead"]}, age=60)
    event(hallu, "suspected_hallucinated_references", {"phantom_refs": ["t_gone"]}, age=50)
    gave_up = card("gave up", "blocked", consecutive_failures=5)
    event(gave_up, "gave_up", {"terminal_provider": True}, age=40)
    deadlock = card("deadlock", "blocked")
    event(deadlock, "blocked", {"reason": "review-required: ready"}, age=30)
    running = card("stale running", "running", claim_expires=now - 86400)
    event(running, "spawned", {"pid": 999_999_999, "started_at": "x"}, age=90000)
    event(running, "worker_bound", {"pid": 999_999_998, "started_at": "x"}, age=90000)
    for tid in ids:
        for i in range(30):
            event(tid, "heartbeat", {"n": i}, age=i)
        for kind in ("progress", "log", "tool_call", "retried", "reprioritized"):
            event(tid, kind, None, age=5)
    return ids


def test_board_diagnostics_do_not_need_heartbeat_rows(board) -> None:
    """Loading only DIAGNOSTIC_EVENT_KINDS gives the same diagnostics as loading every event."""
    from plugins.kanban.dashboard.plugin_api import _compute_task_diagnostics

    with kbc.connect() as conn:
        ids = _seed_board_with_every_event_kind(conn)
        filtered = _compute_task_diagnostics(conn, task_ids=ids)

        rows = {r["id"]: r for r in conn.execute("SELECT * FROM tasks")}
        diag_config = kd.config_from_runtime_config(__import__("hermes_cli.config", fromlist=["x"]).load_config())
        graphs = kb.task_graph_contexts(conn, ids)
        full: dict[str, list[dict]] = {}
        for tid in ids:
            events = conn.execute("SELECT * FROM task_events WHERE task_id = ? ORDER BY id", (tid,)).fetchall()
            runs = conn.execute("SELECT * FROM task_runs WHERE task_id = ? ORDER BY id", (tid,)).fetchall()
            diags = kd.compute_task_diagnostics(rows[tid], events, runs, config=diag_config, graph=graphs.get(tid))
            if diags:
                full[tid] = [d.to_dict() for d in diags]


    assert {d["kind"] for ds in full.values() for d in ds} >= {
        "stuck_in_blocked", "block_unblock_cycling", "stranded_in_ready", "hallucinated_cards",
        "prose_phantom_refs", "repeated_failures",
    }, "scenario board no longer exercises the event-reading rules"
    for tid in ids:
        # ``first_seen_at``/``last_seen_at`` fall back to ``now`` for some rules; compare ignoring a second of skew.
        assert _strip_clock(filtered.get(tid)) == _strip_clock(full.get(tid)), tid
    assert "heartbeat" not in kd.DIAGNOSTIC_EVENT_KINDS


def _strip_clock(diags):
    if not diags:
        return diags
    keep = ("kind", "severity", "title", "count", "data", "actions")
    return [{k: d.get(k) for k in keep} for d in diags]


@pytest.mark.parametrize("kind", [k for k in ("heartbeat", "progress", "log")])
def test_unread_event_kinds_never_change_a_diagnostic(kind: str) -> None:
    """Every rule ignores these kinds: adding them to a task's events leaves its diagnostics untouched."""
    now = int(time.time())
    task = {"id": "t_x", "status": "blocked", "assignee": "b", "created_at": now - 10 * 86400}
    base = [{"id": 1, "kind": "blocked", "payload": "{}", "created_at": now - 3 * 86400, "run_id": None}]
    noisy = base + [{"id": 2 + i, "kind": kind, "payload": None, "created_at": now - i, "run_id": None} for i in range(20)]
    a = [d.to_dict() for d in kd.compute_task_diagnostics(task, base, [], now=now)]
    b = [d.to_dict() for d in kd.compute_task_diagnostics(task, noisy, [], now=now)]
    assert a == b and a, "scenario must produce a diagnostic"


def test_cli_fleet_diagnostics_use_the_same_kind_filter(board) -> None:
    """``hermes kanban diagnostics`` (fleet mode) reads the same reduced event set as the dashboard."""
    from hermes_cli import kanban as kc

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="x", assignee="b")
        conn.execute("INSERT INTO task_events (task_id, kind, created_at) VALUES (?, 'heartbeat', 1)", (tid,))
        conn.execute("INSERT INTO task_events (task_id, kind, created_at) VALUES (?, 'blocked', 2)", (tid,))
        got = kc._rows_by_task(conn, "task_events", [tid], kd.DIAGNOSTIC_EVENT_KINDS)
        everything = kc._rows_by_task(conn, "task_events", [tid])
    assert [r["kind"] for r in got[tid]] == ["created", "blocked"]  # create_task logs ``created``; no heartbeat
    assert {r["kind"] for r in everything[tid]} >= {"heartbeat", "blocked"}
