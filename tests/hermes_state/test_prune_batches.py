"""``SessionDB.prune_sessions`` deletes in small committed batches (one write lock hold each).

A single-transaction prune held the store's write lock for the whole delete (32.7 s on the 10 GB
builder store), stalling the gateway's event-loop thread when it needed the same lock. These
drive the real SessionDB and observe the batches through the module's seams.
"""
import os

import pytest

import hermes_state_prune_batches as batches_mod
from hermes_state import SessionDB
from hermes_state_prune_batches import SessionPruneBatchError

PAYLOAD = "x" * 100


@pytest.fixture()
def make_db(tmp_path):
    opened = []

    def _make(name="state.db"):
        db = SessionDB(tmp_path / name)
        opened.append(db)
        return db

    yield _make
    for db in opened:
        db.close()


@pytest.fixture()
def spy(monkeypatch):
    """Record each batch handed to ``_delete_batch``; a fake clock moves 0.75 s per batch and the
    recorded pauses replace real sleeping."""
    state = {"batches": [], "pauses": [], "now": 0.0, "before": None}
    real = batches_mod._delete_batch

    def spy_delete(db, batch, **kwargs):
        if state["before"] is not None:
            state["before"](len(state["batches"]), batch)
        state["batches"].append(list(batch))
        state["now"] += 0.75
        return real(db, batch, **kwargs)

    monkeypatch.setattr(batches_mod, "_delete_batch", spy_delete)
    monkeypatch.setattr(batches_mod, "_clock", lambda: state["now"])
    monkeypatch.setattr(batches_mod, "_pause", state["pauses"].append)
    monkeypatch.setattr(batches_mod, "PRUNE_BATCH_BYTES", 250)
    return state


def _old_session(db, sid, *, parent=None, end_reason="done", payload=PAYLOAD):
    db.create_session(sid, source="batch", parent_session_id=parent)
    db.append_message(sid, role="user", content=payload)
    db.end_session(sid, end_reason)


def _populate(db, n=6):
    for i in range(n):
        _old_session(db, f"s{i}")


def test_each_batch_is_bounded_and_the_lock_is_free_between_batches(make_db, spy, monkeypatch):
    db = make_db()
    _populate(db)
    free_between = []

    def pause(seconds):
        spy["pauses"].append(seconds)
        got = db._lock.acquire(blocking=False)  # a waiting writer could take it now
        free_between.append(got)
        if got:
            db._lock.release()

    monkeypatch.setattr(batches_mod, "_pause", pause)
    deleted = db.prune_sessions(older_than_days=0, source="batch")

    assert deleted == 6
    # 100 bytes per session, 250 byte cap: two sessions per batch, three batches.
    assert [len(b) for b in spy["batches"]] == [2, 2, 2]
    # A pause after every batch but the last, proportional to how long the batch took.
    assert spy["pauses"] == [0.75 * batches_mod.PRUNE_PAUSE_RATIO] * 2
    assert free_between == [True, True]


def test_a_session_larger_than_the_cap_goes_alone(make_db, spy):
    db = make_db()
    _old_session(db, "a")
    _old_session(db, "big", payload="y" * 1000)
    _old_session(db, "c")

    assert db.prune_sessions(older_than_days=0, source="batch") == 3
    assert ["big"] in spy["batches"]


def test_a_compression_lineage_is_never_split(make_db, spy):
    db = make_db()
    _old_session(db, "a-pre")
    _old_session(db, "root", end_reason="compression", payload="r" * 200)
    _old_session(db, "tip", parent="root", payload="t" * 200)  # root + tip exceed the cap together
    _old_session(db, "z-post")

    assert db.prune_sessions(older_than_days=0, source="batch") == 4
    holding = [b for b in spy["batches"] if "root" in b or "tip" in b]
    assert len(holding) == 1 and {"root", "tip"} <= set(holding[0])


def test_a_session_busy_since_the_select_is_skipped(make_db, spy):
    db = make_db()
    _populate(db)
    holder = f"pid={os.getpid()}:turn=late"

    def go_busy(index, batch):
        if index == 1:  # after the select and the first batch's commit, before this batch runs
            assert db.try_acquire_session_turn_lease(batch[0], holder, ttl_seconds=300.0) is True
            spy["busy"] = batch[0]

    spy["before"] = go_busy
    ids: list[str] = []
    deleted = db.prune_sessions(
        older_than_days=0, source="batch", exclude_active_write_guards=True, deleted_ids=ids)

    assert deleted == 5 and len(ids) == 5
    assert spy["busy"] not in ids
    assert db.get_session(spy["busy"]) is not None


def test_batched_result_equals_the_single_batch_result(make_db, monkeypatch, spy):
    small, whole = make_db("small.db"), make_db("whole.db")
    for db in (small, whole):
        _populate(db, 7)
        _old_session(db, "root", end_reason="compression")
        _old_session(db, "tip", parent="root")
    small_ids: list[str] = []
    whole_ids: list[str] = []

    small_count = small.prune_sessions(older_than_days=0, source="batch", deleted_ids=small_ids)
    assert len(spy["batches"]) > 1
    monkeypatch.setattr(batches_mod, "PRUNE_BATCH_BYTES", 1 << 30)
    spy["batches"].clear()
    whole_count = whole.prune_sessions(older_than_days=0, source="batch", deleted_ids=whole_ids)

    assert len(spy["batches"]) == 1
    assert small_count == whole_count == 9
    assert sorted(small_ids) == sorted(whole_ids)
    assert small.count_prune_matches(older_than_days=0, source="batch") == 0


def test_a_failure_keeps_the_earlier_batches_and_reports_the_count(make_db, spy):
    db = make_db()
    _populate(db)

    def fail_third(index, batch):
        if index == 2:
            raise RuntimeError("disk full")

    spy["before"] = fail_third
    ids: list[str] = []
    with pytest.raises(SessionPruneBatchError, match=r"deleting 4 of 6") as err:
        db.prune_sessions(older_than_days=0, source="batch", deleted_ids=ids)

    assert err.value.deleted == 4
    assert len(ids) == 4
    for sid in ids:
        assert db.get_session(sid) is None
    survivors = [sid for sid in (f"s{i}" for i in range(6)) if sid not in ids]
    assert len(survivors) == 2 and all(db.get_session(sid) is not None for sid in survivors)
