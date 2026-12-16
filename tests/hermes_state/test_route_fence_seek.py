"""The shared-index route fence seeks ``idx_gateway_routing_session`` instead of scanning the table.

``retire_gateway_routes`` (``fence_shared_routes``) used to read every ``gateway_routing`` row,
``json.loads`` each entry and delete per row, all inside the write transaction: seconds of CPU and a
held writer lock on a 70k-row table. It now selects only the rows naming the retired ids and applies
the same namespace rule to them.
"""
import json

import pytest

from hermes_state import SessionDB
from hermes_state_mutation_retirement import fence_shared_routes, route_fence_key


def _route(sid):
    return json.dumps({"session_id": sid})


@pytest.fixture
def db(tmp_path):
    with SessionDB(db_path=tmp_path / "state.db") as db:
        yield db


def _seed(db, rows):
    def _do(conn):
        conn.executemany("INSERT INTO gateway_routing(scope,session_key,entry_json,updated_at) VALUES('',?,?,0)", rows)
    db._execute_write(_do)


def _keys(db):
    return sorted(db.load_gateway_routing_entries(scope=""))


def test_fence_drops_exactly_the_rows_the_namespace_rule_names(db):
    db.create_session("held", source="telegram")  # this store holds a session of that id: no launch fence
    _seed(db, [
        ("agent:alpha:t:1", _route("gone")),       # the retiring profile's route: dropped
        ("agent:main:t:2", _route("gone")),        # launch-keyed route to an id this store lacks: dropped
        ("agent:beta:t:3", _route("gone")),        # another profile's route to the same id: stays
        ("agent:alpha:t:4", _route("other")),      # an id not being retired: stays
        ("agent:alpha:t:5", "not json"),           # malformed JSON names no target: stays
        ("agent:alpha:t:6", json.dumps({"session_id": 7})),  # not a string id: stays
        ("agent:alpha:t:7", json.dumps(["gone"])),  # not an object: stays
        ("agent:main:t:8", _route("held")),        # launch route to an id this store holds: stays
        ("agent:alpha:t:9", _route("held")),       # the retiring profile's route to it: dropped
    ])
    db.retire_gateway_routes(["gone", "held"], namespace="alpha")
    assert _keys(db) == ["agent:alpha:t:4", "agent:alpha:t:5", "agent:alpha:t:6", "agent:alpha:t:7",
                         "agent:beta:t:3", "agent:main:t:8"]
    fences = {key for (key,) in db._read_all("SELECT key FROM state_meta", ())}
    assert {route_fence_key("alpha", "gone"), route_fence_key("main", "gone"),
            route_fence_key("alpha", "held")} <= fences
    assert route_fence_key("main", "held") not in fences


def test_fence_query_seeks_the_session_index(db):
    _seed(db, [(f"agent:alpha:t:{i}", _route(f"s{i}")) for i in range(50)])
    statements = []

    def _do(conn):
        conn.set_trace_callback(statements.append)
        try:
            fence_shared_routes(conn, "alpha", ["s1", "s2"])
        finally:
            conn.set_trace_callback(None)
    db._execute_write(_do)
    select = next(sql for sql in statements if sql.lstrip().startswith("SELECT scope,session_key,entry_json"))
    plan = " ".join(row[3] for row in db._read_all("EXPLAIN QUERY PLAN " + select, ()))
    assert "idx_gateway_routing_session" in plan and "SCAN gateway_routing" not in plan
    assert len(_keys(db)) == 48  # s1 and s2 dropped
