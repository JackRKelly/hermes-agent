"""The change watcher reads ``sessions`` rows only while someone could receive ``sessions.changed``.

Real temp HERMES_HOME and real SQLite; the listener set is the real ``_live_transports``.
"""

import sqlite3

import pytest

from tui_gateway import server


@pytest.fixture()
def idle_watcher(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text("display: {}\n")
    monkeypatch.setattr(server, "_hermes_home", str(tmp_path))
    monkeypatch.setattr(server, "_cfg_cache", None)
    monkeypatch.setattr(server, "_change_sigs", {})
    monkeypatch.setattr(server, "_change_checked_at", {})
    monkeypatch.setattr(server, "_change_broadcast_at", {})
    monkeypatch.setattr(server, "_sessions_db_sig_cache", {})
    monkeypatch.setattr(server, "_live_transports", set())
    monkeypatch.setattr(server, "_stdio_is_rpc_channel", False)
    monkeypatch.setattr(server, "_served_profile_homes", [])

    events = []
    monkeypatch.setattr(server, "_broadcast_global_event", lambda ev, payload=None: events.append(ev))
    reads = []
    real_sig = server._session_db_content_sig
    monkeypatch.setattr(server, "_session_db_content_sig", lambda p: reads.append(p) or real_sig(p))
    return tmp_path, events, reads


def _write(db_path, sql):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, title TEXT, message_count INTEGER)")
    conn.execute("CREATE TABLE IF NOT EXISTS gateway_heartbeats (id TEXT PRIMARY KEY, beat REAL)")
    conn.execute(sql)
    conn.commit()
    conn.close()


def test_no_client_means_no_sessions_read(idle_watcher):
    home, events, reads = idle_watcher
    _write(home / "state.db", "INSERT OR REPLACE INTO sessions VALUES ('s1', 'a', 1)")

    for tick in range(6):
        server._broadcast_watched_changes(now=tick * 10.0)

    assert reads == []
    assert events == []


def test_change_made_while_idle_reaches_a_client_that_connects_later(idle_watcher):
    home, events, reads = idle_watcher
    db = home / "state.db"
    _write(db, "INSERT OR REPLACE INTO sessions VALUES ('s1', 'a', 1)")
    server._live_transports.add(object())
    server._broadcast_watched_changes(now=0.0)  # baseline while a client is there
    server._live_transports.clear()

    _write(db, "UPDATE sessions SET title = 'renamed'")
    server._broadcast_watched_changes(now=10.0)
    assert reads and events == []  # only the baseline read; nothing probed while idle

    server._live_transports.add(object())
    server._broadcast_watched_changes(now=20.0)

    assert events == ["sessions.changed"]


def test_with_a_client_a_real_change_broadcasts_once_and_a_heartbeat_never(idle_watcher):
    home, events, reads = idle_watcher
    db = home / "state.db"
    _write(db, "INSERT OR REPLACE INTO sessions VALUES ('s1', 'a', 1)")
    server._live_transports.add(object())
    server._broadcast_watched_changes(now=0.0)

    _write(db, "INSERT OR REPLACE INTO gateway_heartbeats VALUES ('b', 1)")
    server._broadcast_watched_changes(now=10.0)
    assert events == []

    _write(db, "UPDATE sessions SET message_count = 2")
    server._broadcast_watched_changes(now=20.0)
    server._broadcast_watched_changes(now=30.0)

    assert events == ["sessions.changed"]


def test_sessions_are_probed_at_most_once_per_broadcast_floor(idle_watcher):
    home, _events, reads = idle_watcher
    _write(home / "state.db", "INSERT OR REPLACE INTO sessions VALUES ('s1', 'a', 1)")
    server._live_transports.add(object())

    for tick in range(8):  # 0.5 s watcher ticks over 4 s
        server._broadcast_watched_changes(now=tick * 0.5)

    assert len(reads) == 2
