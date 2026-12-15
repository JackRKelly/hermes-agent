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

    def spy_delete(db, units, **kwargs):
        batch = [sid for unit in units for sid in unit]  # a batch is a list of lineage units
        if state["before"] is not None:
            state["before"](len(state["batches"]), batch)
        state["batches"].append(batch)
        state["now"] += 0.75
        return real(db, units, **kwargs)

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
    # A pause after the tombstone reap (its own write, before the batches; the fake clock does not
    # move during it) and after every batch but the last, proportional to how long it took.
    assert spy["pauses"] == [0.0] + [0.75 * batches_mod.PRUNE_PAUSE_RATIO] * 2
    assert free_between == [True, True, True]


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


def _lineage(db, root="root", tip="tip"):
    _old_session(db, root, end_reason="compression", payload="r" * 200)
    _old_session(db, tip, parent=root, payload="t" * 200)


def _before_batch_holding(spy, member, act):
    """Run *act* once, right before the batch holding *member* (after the select and any earlier
    batch's commit): the window a concurrent writer gets in a prune that takes minutes."""
    def hook(index, batch):
        if member in batch and not spy.get("acted"):
            spy["acted"] = True
            act()
    spy["before"] = hook


def test_a_tip_reopened_since_the_select_keeps_its_whole_lineage(make_db, spy):
    db = make_db()
    _populate(db, 2)
    _lineage(db)
    _before_batch_holding(spy, "root", lambda: db.reopen_session("tip"))

    ids: list[str] = []
    db.prune_sessions(older_than_days=0, source="batch", deleted_ids=ids)

    assert spy["acted"]
    # The reopened tip is a chat in use: its compression ancestor must not be cut off from it.
    assert db.get_session("root") is not None and db.get_session("tip") is not None
    assert "root" not in ids and "tip" not in ids


def test_a_lineage_pinned_since_the_select_is_kept(make_db, spy):
    db = make_db()
    _populate(db, 2)
    _lineage(db)
    _before_batch_holding(spy, "root", lambda: db.set_session_pinned("tip", True))

    ids: list[str] = []
    db.prune_sessions(older_than_days=0, source="batch", deleted_ids=ids)

    assert spy["acted"]
    assert db.get_session("root") is not None and db.get_session("tip") is not None
    assert "root" not in ids and "tip" not in ids


def test_recheck_follows_pins_above_the_selected_tail(make_db):
    db = make_db()
    _old_session(db, "top", end_reason="compression")
    _old_session(db, "mid", parent="top", end_reason="compression")
    _old_session(db, "leaf", parent="mid")
    _old_session(db, "other")
    # Only the ancestor outside this batch was pinned, as on older stores.
    db._write_sql("UPDATE sessions SET pinned=1 WHERE id='top'")
    with db._read_ctx() as conn:
        assert batches_mod._units_still_prunable(
            db, conn, [["leaf"], ["other"]], exclude_active_write_guards=True,
            exclude_pinned=True) == ["other"]


def test_batch_does_not_scan_sessions_or_routes(make_db, spy):
    db = make_db()
    _old_session(db, "gone")
    db._write_sql("INSERT INTO gateway_routing VALUES ('', 'broken', 'not JSON', 0)")
    statements = []

    def add_route():
        db.save_gateway_routing_entry("late", '{"session_id":"gone"}', scope="extra")
        db._conn.set_trace_callback(statements.append)

    _before_batch_holding(spy, "gone", add_route)
    try:
        assert db.prune_sessions(older_than_days=0, source="batch") == 1
    finally:
        db._conn.set_trace_callback(None)
    assert db.load_gateway_routing_entries(scope="extra") == {}
    assert db.load_gateway_routing_entries() == {"broken": "not JSON"}
    # Inspect the actual batch SQL, not a copy of the predicates in the test.
    for marker in ("s.ended_at IS NOT NULL", "FROM gateway_routing"):
        sql = next(stmt for stmt in statements if marker in stmt)
        plan = [row[3] for row in db._conn.execute("EXPLAIN QUERY PLAN " + sql)]
        assert not any(step.split()[:2] in (["SCAN", "p"], ["SCAN", "s"], ["SCAN", "gateway_routing"])
                       for step in plan), plan


def test_a_pinned_session_is_still_deleted_when_the_filter_opted_in(make_db, spy):
    db = make_db()
    _lineage(db)
    db.set_session_pinned("tip", True)

    assert db.prune_sessions(older_than_days=0, source="batch", include_pinned=True) == 2
    assert db.get_session("root") is None and db.get_session("tip") is None


def test_a_lineage_busy_since_the_select_is_kept_whole(make_db, spy):
    db = make_db()
    _lineage(db)
    holder = f"pid={os.getpid()}:turn=late"
    _before_batch_holding(
        spy, "root", lambda: db.try_acquire_session_turn_lease("tip", holder, ttl_seconds=300.0))

    assert db.prune_sessions(older_than_days=0, source="batch", exclude_active_write_guards=True) == 0
    assert db.get_session("root") is not None and db.get_session("tip") is not None


def test_a_local_conversation_stays_in_one_batch(make_db, monkeypatch, tmp_path):
    """A reset conversation (owner + its reset child) is one unit, however small the byte cap."""
    from tests.hermes_state.test_target_advance_fence import _local_session, _mutate
    import hermes_state_runtime as rt

    db = make_db()
    epoch = rt.begin_runtime_epoch(db, instance_id="owner")
    owner = _local_session(db, epoch, tmp_path)
    child = _mutate(db, epoch, owner, "reset")["target_session_id"]
    for sid in (owner, child):
        db.append_message(sid, role="user", content="x" * 500)
    _old_session(db, "other-a")
    _old_session(db, "other-z")

    ids = ["other-a", owner, child, "other-z"]
    monkeypatch.setattr(batches_mod, "PRUNE_BATCH_BYTES", 250)
    units = batches_mod._lineage_units(db, ids)
    batches = batches_mod.plan_prune_batches(db, ids)

    assert sorted(owner_unit for owner_unit in units if owner in owner_unit)[0] == sorted([owner, child])
    holding = [b for b in batches if any(owner in unit for unit in b)]
    assert len(holding) == 1 and any(child in unit for unit in holding[0])


def test_by_owner_receipt_read_retires_the_same_keys_as_the_full_scan(tmp_path):
    from tests.hermes_state.test_target_advance_fence import _local_session, _mutate
    import hermes_state_runtime as rt
    from hermes_state_local import retire_local_receipts

    def build(name):
        db = SessionDB(tmp_path / name)
        epoch = rt.begin_runtime_epoch(db, instance_id="owner")
        owner = _local_session(db, epoch, tmp_path)
        child = _mutate(db, epoch, owner, "reset")["target_session_id"]
        return db, owner, child

    def meta_keys(db):
        return [row[0] for row in db._read_all("SELECT key FROM state_meta ORDER BY key")]

    for whole in (True, False):  # the whole conversation / only its first segment
        full, owner, child = build("full.db")
        owned, owner2, child2 = build("owned.db")  # the reset child's id is random per store
        before = meta_keys(full)
        full._execute_write(lambda conn: retire_local_receipts(
            conn, [owner, child] if whole else [owner], by_owner=False))
        owned._execute_write(lambda conn: retire_local_receipts(
            conn, [owner2, child2] if whole else [owner2], by_owner=True))
        assert meta_keys(owned) == meta_keys(full)
        if whole:
            assert meta_keys(full) != before  # the receipt really went: the comparison is not vacuous
        full.close()
        owned.close()
        for name in ("full.db", "owned.db"):
            for suffix in ("", "-wal", "-shm"):
                (tmp_path / (name + suffix)).unlink(missing_ok=True)


def test_a_continuation_created_since_the_select_keeps_its_lineage(make_db, spy):
    db = make_db()
    _populate(db, 2)
    _lineage(db)

    def continue_tip():
        db.reopen_session("tip")
        db.append_message("tip", role="user", content=PAYLOAD)
        db.end_session("tip", "compression")
        db.create_session("tip2", source="batch", parent_session_id="tip")

    _before_batch_holding(spy, "root", continue_tip)

    ids: list[str] = []
    db.prune_sessions(older_than_days=0, source="batch", deleted_ids=ids)

    assert spy["acted"]
    assert all(db.get_session(sid) is not None for sid in ("root", "tip", "tip2"))
    assert db.get_session("tip2")["parent_session_id"] == "tip"
    assert "root" not in ids and "tip" not in ids
