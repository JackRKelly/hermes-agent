"""state_meta prefix reads are key-range SEARCHes (not LIKE scans) and return the LIKE-equivalent rows."""
import json

import pytest

from hermes_state import SessionDB
from hermes_state_common import meta_prefix_range


@pytest.fixture()
def db(tmp_path):
    session_db = SessionDB(db_path=tmp_path / "state.db")
    yield session_db
    session_db.close()


def _plan(db, prefix):
    where, params = meta_prefix_range(prefix)
    with db._read_ctx() as conn:
        return " | ".join(r[-1] for r in conn.execute(
            f"EXPLAIN QUERY PLAN SELECT key, value FROM state_meta WHERE {where}", params))


@pytest.mark.parametrize("prefix", ["loop:", "heartbeat:", "pre%", "a_b", "fts_", "x*", "y?", "z["])
def test_plan_is_index_search_not_scan(db, prefix):
    plan = _plan(db, prefix)
    assert "SEARCH" in plan and "key>? AND key<?" in plan, plan
    assert "SCAN" not in plan, plan


def test_list_meta_prefix_plan_is_search(db):
    seen = []
    orig = db._read_all
    db._read_all = lambda sql, params=(): (seen.append(sql), orig(sql, params))[1]
    db.list_meta_prefix("loop:")
    assert seen and "LIKE" not in seen[0].upper()
    with db._read_ctx() as conn:
        plan = " ".join(r[-1] for r in conn.execute("EXPLAIN QUERY PLAN " + seen[0], meta_prefix_range("loop:")[1]))
    assert "SEARCH" in plan and "SCAN" not in plan, plan


def test_rows_match_literal_prefix_and_neighbours_excluded(db):
    for key in ["loop:a", "loop:b", "loop:", "loop;x", "loop9", "looq:a", "loo:a", "LOOP:a", "loop"]:
        db.set_meta(key, key)
    assert sorted(k for k, _ in db.list_meta_prefix("loop:")) == ["loop:", "loop:a", "loop:b"]


@pytest.mark.parametrize("prefix,expected", [
    ("pre%", ["pre%fix"]),
    ("pre_", ["pre_fix"]),
    ("pre*", ["pre*fix"]),
    ("pre?", ["pre?fix"]),
    ("pre[", ["pre[fix"]),
    ("a\\", ["a\\b"]),
])
def test_wildcard_characters_are_literal(db, prefix, expected):
    for key in ["pre%fix", "pre_fix", "pre*fix", "pre?fix", "pre[fix", "preXfix", "a\\b", "aXb", "prefix"]:
        db.set_meta(key, "1")
    assert [k for k, _ in db.list_meta_prefix(prefix)] == expected


def test_empty_prefix_is_empty(db):
    db.set_meta("loop:a", "1")
    assert db.list_meta_prefix("") == []


def test_non_ascii_and_max_codepoint_prefix(db):
    for key in ["é:a", "é:", "ê:a", "\U0010ffff", "\U0010ffffx", "\U0010fffe"]:
        db.set_meta(key, "1")
    assert sorted(k for k, _ in db.list_meta_prefix("é:")) == ["é:", "é:a"]
    assert sorted(k for k, _ in db.list_meta_prefix("\U0010ffff")) == ["\U0010ffff", "\U0010ffffx"]


def test_heartbeat_and_loop_idle_checks(db):
    from hermes_cli.heartbeat import HeartbeatState, store_has_active_heartbeat
    from hermes_cli.loops import store_has_active_loop

    assert not store_has_active_heartbeat(db) and not store_has_active_loop(db)

    db.set_meta("heartbeat:s1", HeartbeatState(prompt="p", interval_seconds=60, status="paused").to_json())
    db.set_meta("loop:s1", json.dumps({"prompt": "p", "status": "cleared"}))
    assert not store_has_active_heartbeat(db) and not store_has_active_loop(db)

    db.set_meta("heartbeat:s2", HeartbeatState(prompt="p", interval_seconds=60).to_json())
    db.set_meta("loop:s2", json.dumps({"prompt": "p", "status": "active"}))
    assert store_has_active_heartbeat(db) and store_has_active_loop(db)


def test_unreadable_rows_count_as_active(db):
    from hermes_cli.heartbeat import store_has_active_heartbeat
    from hermes_cli.loops import store_has_active_loop

    db.set_meta("heartbeat:bad", "not json")
    db.set_meta("loop:bad", "not json")
    assert store_has_active_heartbeat(db) and store_has_active_loop(db)
