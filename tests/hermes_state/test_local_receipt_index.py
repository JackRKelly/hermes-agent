"""The local creation receipts are scanned through covering indexes, never by parsing every value.

Receipts weigh tens of KB each (843 MB for 25k rows on the default store). ``moved_receipts``, the boot
receipt scan and the lineage listing used to run ``json_valid`` / ``json_extract`` over every value, which
read each one's overflow pages: most of the gateway's ``pread`` time. They now read only
``idx_state_meta_local_receipt`` / ``idx_state_meta_local_lineage``, whose entries are the extracted fields.
"""
import json

import pytest

from gateway.session_local_recovery import _BOOT_RECEIPTS_SQL
from hermes_state import SessionDB
from hermes_state_local import (
    POLICY_PREFIX, local_lineage_index, moved_receipts, retire_local_receipts)


@pytest.fixture
def db(tmp_path):
    with SessionDB(db_path=tmp_path / "state.db") as db:
        yield db


def _receipt(owner, target, route, lineage=None):
    return json.dumps({"session_id": owner, "route": route, "entry": {"session_id": target},
                       "lineage": lineage or [owner], "pad": "x" * 2000})


def _seed(db, receipts, sessions=()):
    def _do(conn):
        for sid, route in sessions:
            conn.execute("INSERT INTO sessions(id, source, session_key, started_at) VALUES(?, 'telegram', ?, 0)",
                         (sid, route))
        conn.executemany("INSERT INTO state_meta(key, value) VALUES(?, ?)",
                         [(POLICY_PREFIX + owner, raw) for owner, raw in receipts])
    db._execute_write(_do)


def _plan(conn, sql, params=()):
    return " | ".join(row[-1] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params))


def _count_json_valid(conn):
    """Count how often SQLite evaluates ``json_valid`` (the per-row parse the old scans paid)."""
    calls = []
    conn.create_function("json_valid", 1, lambda text: calls.append(1) or 1, deterministic=True)
    return calls


def test_receipt_index_is_partial(db):
    # A full index also covers the reads but parses unrelated state on every write.
    with db._read_ctx() as conn:
        row = conn.execute("SELECT partial FROM pragma_index_list('state_meta') "
                           "WHERE name = 'idx_state_meta_local_receipt'").fetchone()
        assert row is not None and row[0] == 1


def test_moved_receipts_reads_no_receipt_value(db):
    _seed(db, [(f"o{i}", _receipt(f"o{i}", f"t{i}", f"route-{i}")) for i in range(40)]
          + [("bad", "not json"), ("arr", json.dumps(["x"]))],
          sessions=[("t1", "route-1"), ("t2", "moved-lane"), ("t3", None), ("bad", "lane"), ("arr", "lane")])
    with db._read_ctx() as conn:
        assert moved_receipts(conn) == {"o2": ("t2", "telegram")}  # corrupt and non-object receipts name nothing
        assert moved_receipts(conn, {"t1"}) == {}
        statements = []
        conn.set_trace_callback(statements.append)
        calls = _count_json_valid(conn)
        assert moved_receipts(conn) == {"o2": ("t2", "telegram")}
        conn.set_trace_callback(None)
        assert not calls, f"json_valid ran {len(calls)} times: the receipts were parsed again"
        select = next(sql for sql in statements if "FROM state_meta m JOIN sessions" in sql)
        plan = _plan(conn, select)
        assert "COVERING INDEX idx_state_meta_local_receipt" in plan, plan


def test_boot_scan_and_retire_scan_read_no_receipt_value(db):
    _seed(db, [(f"o{i}", _receipt(f"o{i}", f"o{i}", f"r{i}")) for i in range(30)] + [("bad", "{")],
          sessions=[(f"o{i}", f"r{i}") for i in range(30)])
    with db._read_ctx() as conn:
        start = len(POLICY_PREFIX) + 1
        params = (start, "gateway.viewer_close.v1:", start)
        assert "COVERING INDEX idx_state_meta_local_receipt" in _plan(conn, _BOOT_RECEIPTS_SQL, params)
        before = sorted(row[0] for row in conn.execute(_BOOT_RECEIPTS_SQL, params))
        calls = _count_json_valid(conn)
        assert sorted(row[0] for row in conn.execute(_BOOT_RECEIPTS_SQL, params)) == before
        assert not calls
    assert len(before) == 31  # every open row, and the malformed receipt (no target row, so it restores as before)

    def _retire(conn):
        statements = []
        conn.set_trace_callback(statements.append)
        retire_local_receipts(conn, {"o3", "o4"})
        conn.set_trace_callback(None)
        # (the index upkeep on the two deleted rows parses those rows only; the scan itself must not)
        scan = next(sql for sql in statements if sql.lstrip().startswith("SELECT key,"))
        assert "COVERING INDEX idx_state_meta_local_receipt" in _plan(conn, scan)
    db._execute_write(_retire)
    keys = {row[0] for row in db._read_all("SELECT key FROM state_meta", ())}
    assert POLICY_PREFIX + "o3" not in keys and POLICY_PREFIX + "o4" not in keys
    assert POLICY_PREFIX + "o5" in keys and POLICY_PREFIX + "bad" in keys  # a malformed receipt stays


def test_lineage_scan_reads_only_reset_receipts(db):
    _seed(db, [(f"o{i}", _receipt(f"o{i}", f"o{i}", f"r{i}")) for i in range(30)]
          + [("reset", _receipt("reset", "c2", "rr", lineage=["reset", "c2"])), ("bad", "not json"),
             ("odd", json.dumps({"session_id": "odd", "lineage": "nope"}))])
    with db._read_ctx() as conn:
        statements = []
        conn.set_trace_callback(statements.append)
        _, heads = local_lineage_index(conn)
        conn.set_trace_callback(None)
        assert [owner for owner, _ in heads.values()] == ["reset"]  # the malformed and non-list receipts name none
        select = next(sql for sql in statements if sql.startswith("SELECT value FROM state_meta"))
        assert "idx_state_meta_local_lineage" in _plan(conn, select)
        calls = _count_json_valid(conn)  # only the one reset receipt is read, and only by Python
        local_lineage_index(conn)
        assert not calls


def test_indexes_follow_receipt_writes(db):
    _seed(db, [("o1", _receipt("o1", "t1", "r1"))], sessions=[("t1", "other")])
    with db._read_ctx() as conn:
        assert moved_receipts(conn) == {"o1": ("t1", "telegram")}

    def _rewrite(conn):
        conn.execute("UPDATE state_meta SET value=? WHERE key=?", (_receipt("o1", "t1", "other"), POLICY_PREFIX + "o1"))
    db._execute_write(_rewrite)
    with db._read_ctx() as conn:
        assert moved_receipts(conn) == {}
