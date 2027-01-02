"""A worker no gateway ever admitted is requeued free of charge, once in a row.

Regression for the Dec 23/29 and Dec 30 restarts: the old gateway kept starting cards while it
drained, nothing admitted them, each worker gave up after ``OWNER_WAIT_S`` of silence and exited 1,
and the new gateway booked three or more identical crashes as one systemic trip that blocked the
cards. The worker now exits ``KANBAN_UNADMITTED_EXIT_CODE`` when it was never admitted, and the
dead-worker sweep requeues that like any other stop the gateway caused, unless the board shows an
``owner_admitted`` receipt (an admission can commit while its answer is lost).
"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path

import psutil
import pytest

from hermes_cli import gateway_client, kanban_worker_client
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_preclaim as kbpc

UNADMITTED = kb.KANBAN_UNADMITTED_EXIT_CODE


def _absent_pid(base: int) -> int:
    pid = base
    while psutil.pid_exists(pid):
        pid += 1
    return pid


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    (home / "profiles" / "alpha").mkdir(parents=True)
    (home / "profiles" / "alpha" / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    connection = kbc.connect()
    yield connection
    connection.close()


_pids = iter(range(3_700_000, 3_800_000, 7))


def _dead_attempt(conn, tid, *, exit_code, review=False, admitted=False):
    """Claim ``tid`` (from ``review`` or ``ready``), then leave its worker dead with ``exit_code``."""
    if review:
        conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (tid,))
        conn.commit()
    claimed = kbpc.claim_routed(conn, tid, "alpha", "review" if review else "ready", ttl_seconds=900)
    assert claimed is not None
    pid = _absent_pid(next(_pids))
    kbd._set_worker_pid(conn, tid, pid, run_id=claimed.current_run_id, claim_lock=claimed.claim_lock)
    if admitted:
        conn.execute("INSERT INTO task_events (task_id, run_id, kind, payload, created_at) VALUES (?, ?, ?, ?, ?)",
                     (tid, claimed.current_run_id, "owner_admitted",
                      json.dumps({"db": "/nonexistent", "session_id": "s", "request_id": "r", "pid": 1, "birth": 1.0}),
                      int(time.time())))
        conn.commit()
    kbd._record_worker_exit(pid, exit_code << 8)
    return claimed.current_run_id


def _row(conn, table, key):
    return dict(conn.execute(f"SELECT * FROM {table} WHERE id = ?", (key,)).fetchone())


def _tick(conn):
    return kbd.dispatch_once(conn, max_spawn=0, stale_timeout_seconds=0)


@pytest.mark.parametrize("review", [False, True])
def test_an_unadmitted_worker_goes_back_to_its_source_status_free(conn, review):
    tid = kb.create_task(conn, title="t", assignee="alpha")
    run_id = _dead_attempt(conn, tid, exit_code=UNADMITTED, review=review)
    result = _tick(conn)
    task, run = _row(conn, "tasks", tid), _row(conn, "task_runs", run_id)
    assert result.crashed == [] and result.auto_blocked == []
    assert (task["status"], task["consecutive_failures"], run["outcome"]) == ("review" if review else "ready", 0, "reclaimed")
    assert "no gateway admitted" in run["error"] and "without counting a failure" in run["error"]
    assert json.loads(run["metadata"])["unadmitted"] is True


def test_three_unadmitted_workers_in_one_sweep_block_nothing(conn):
    ids = [kb.create_task(conn, title=f"t{i}", assignee="alpha") for i in range(3)]
    for tid in ids:
        _dead_attempt(conn, tid, exit_code=UNADMITTED)
    result = _tick(conn)
    assert result.crashed == [] and result.auto_blocked == []
    assert [_row(conn, "tasks", tid)["status"] for tid in ids] == ["ready"] * 3


def test_the_same_card_unadmitted_twice_in_a_row_is_charged_not_systemic(conn):
    ids = [kb.create_task(conn, title=f"t{i}", assignee="alpha") for i in range(3)]
    for tid in ids:
        _dead_attempt(conn, tid, exit_code=UNADMITTED)
    _tick(conn)
    second = {tid: _dead_attempt(conn, tid, exit_code=UNADMITTED) for tid in ids}
    result = _tick(conn)
    # Charged as ordinary crashes, yet three identical ones are not the systemic same-error trip.
    assert sorted(result.crashed) == sorted(ids) and result.auto_blocked == []
    for tid, run_id in second.items():
        task, run = _row(conn, "tasks", tid), _row(conn, "task_runs", run_id)
        assert (task["status"], task["consecutive_failures"], run["outcome"]) == ("ready", 1, "crashed")
        assert "again: charged" in run["error"]


def test_an_attempt_that_ended_another_way_resets_the_free_requeue(conn):
    tid = kb.create_task(conn, title="t", assignee="alpha")
    _dead_attempt(conn, tid, exit_code=UNADMITTED)
    _tick(conn)
    _dead_attempt(conn, tid, exit_code=2)
    _tick(conn)
    run_id = _dead_attempt(conn, tid, exit_code=UNADMITTED)
    _tick(conn)
    assert _row(conn, "task_runs", run_id)["outcome"] == "reclaimed"


def test_the_exit_code_with_an_owner_receipt_is_not_a_gateway_stop(conn):
    """The admission may have committed while its answer was lost: the owner may be running the turn."""
    from hermes_cli.kanban_owner_recovery import _apply_gateway_stop

    def booked(admitted):
        tid = kb.create_task(conn, title=f"t{admitted}", assignee="alpha")
        _dead_attempt(conn, tid, exit_code=UNADMITTED, admitted=admitted)
        dead = kbd._classify_dead_worker_exit(1, "lock", None)
        dead.kind, dead.code = "nonzero_exit", UNADMITTED
        _apply_gateway_stop(conn, tid, 1, dead)
        return dead

    assert booked(admitted=False).gateway_stopped is True
    dead = booked(admitted=True)
    assert dead.gateway_stopped is False and dead.event_kind == "crashed" and "unadmitted" not in dead.event_payload


def test_another_exit_without_a_receipt_is_still_a_crash(conn):
    tid = kb.create_task(conn, title="t", assignee="alpha")
    run_id = _dead_attempt(conn, tid, exit_code=1)
    _tick(conn)
    assert (_row(conn, "task_runs", run_id)["outcome"], _row(conn, "tasks", tid)["consecutive_failures"]) == ("crashed", 1)


def test_the_exit_code_is_not_one_a_worker_already_uses():
    assert UNADMITTED not in {0, 1, kb.KANBAN_RATE_LIMIT_EXIT_CODE, kb.KANBAN_TERMINAL_PROVIDER_EXIT_CODE}


# -- the worker client ---------------------------------------------------------------------------


def _owner(*, admit):
    @asynccontextmanager
    async def connect():
        class _Client:
            events = asyncio.Queue()

            async def rpc(self, method, **params):
                if method == "kanban.run":
                    if not admit:
                        raise TimeoutError("no answer")
                    return {"session_id": "s1", "receipt": {"status": "running", "admission_id": "a1"}}
                raise TimeoutError("owner went silent after admitting")

        yield _Client()

    return connect


async def _no_sleep(_seconds):
    return None


@pytest.fixture
def silent_owner_worker(monkeypatch, tmp_path):
    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)
    monkeypatch.setattr(kanban_worker_client.asyncio, "sleep", _no_sleep)
    # Every wait counts as exhausted at once: the owner has been silent for longer than OWNER_WAIT_S.
    monkeypatch.setattr(kanban_worker_client._Claim, "silent_for", lambda self: kanban_worker_client.OWNER_WAIT_S)
    return str(tmp_path / "kanban.db")


@pytest.mark.asyncio
async def test_a_never_admitted_worker_gives_up_unadmitted(monkeypatch, silent_owner_worker):
    monkeypatch.setattr(gateway_client, "connect_gateway", _owner(admit=False))
    with pytest.raises(kanban_worker_client.OwnerNeverAdmittedError):
        await kanban_worker_client.run({"task_id": "t1"}, silent_owner_worker)


def _submit_exit(monkeypatch, exc, capsys, conn):
    async def fail(*_args):
        raise exc

    monkeypatch.setenv("HERMES_KANBAN_BOARD", "default")
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t1")
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "1")
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", "lock")
    # The submitter checks for retained work even when placement is off.
    monkeypatch.setenv("HERMES_KANBAN_DB", str(kb.kanban_db_path()))
    # The submitter reads the run's profile first, so the run has to exist.
    with kb.write_txn(conn):
        conn.execute("INSERT INTO task_runs (id, task_id, profile, status, started_at) VALUES (1, 't1', 'alpha', 'running', 0)")
    monkeypatch.setattr(kanban_worker_client, "run", fail)
    code = kanban_worker_client._submit()
    return code, capsys.readouterr().err


def test_the_unadmitted_exit_code_is_returned_and_the_message_is_printed(monkeypatch, capsys, conn):
    code, err = _submit_exit(monkeypatch, kanban_worker_client.OwnerNeverAdmittedError("Kanban owner silent for 180s"), capsys, conn)
    assert code == UNADMITTED and "Kanban owner silent for 180s" in err


def test_every_other_failure_keeps_exit_one(monkeypatch, capsys, conn):
    code, err = _submit_exit(monkeypatch, gateway_client.GatewayClientError("Kanban owner silent for 180s"), capsys, conn)
    assert code == 1 and "Kanban owner silent for 180s" in err


@pytest.mark.asyncio
async def test_a_worker_admitted_before_the_owner_went_silent_keeps_exit_one(monkeypatch, silent_owner_worker):
    monkeypatch.setattr(gateway_client, "connect_gateway", _owner(admit=True))
    with pytest.raises(gateway_client.GatewayClientError) as raised:
        await kanban_worker_client.run({"task_id": "t1"}, silent_owner_worker)
    assert not isinstance(raised.value, kanban_worker_client.OwnerNeverAdmittedError)
