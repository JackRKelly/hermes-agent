"""The state.db writer lets its WAL fill before copying pages back, unless the operator set a cadence.

Checkpointing every ~1000 pages (SQLite's default) copies the hot FTS/index pages back once per ~30 commits;
checkpointing at the WAL size cap copies each once. Durability is unaffected: commits are synced to the WAL.
"""

import sqlite3

import pytest

import hermes_state_wal as wal
from hermes_state import SessionDB


def _autocheckpoint(db: SessionDB) -> int:
    return db._conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0]


@pytest.fixture
def config(monkeypatch):
    cfg: dict = {}
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: cfg)
    return cfg


def test_writer_defaults_to_the_wal_size_cap(tmp_path, config) -> None:
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        assert _autocheckpoint(db) == wal.WRITER_WAL_AUTOCHECKPOINT_PAGES
        # The page count must never exceed the file cap, or journal_size_limit would trim a WAL still in use.
        page_size = db._conn.execute("PRAGMA page_size").fetchone()[0]
        assert wal.WRITER_WAL_AUTOCHECKPOINT_PAGES * (page_size + 24) <= wal._WAL_SIZE_LIMIT_BYTES
    finally:
        db.close()


def test_configured_cadence_wins_over_the_writer_default(tmp_path, config) -> None:
    config["database"] = {"wal_autocheckpoint": 250}
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        assert _autocheckpoint(db) == 250
    finally:
        db.close()


def test_other_connections_keep_sqlite_default(tmp_path, config) -> None:
    """Only the writer opts in: ``apply_database_pragmas`` without the argument leaves the default alone."""
    conn = sqlite3.connect(tmp_path / "other.db")
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        wal.apply_database_pragmas(conn, db_label="other.db")
        assert conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == 1000
    finally:
        conn.close()


def test_default_survives_an_unreadable_config(tmp_path, monkeypatch) -> None:
    def boom():
        raise RuntimeError("config unreadable")

    monkeypatch.setattr("hermes_cli.config.load_config_readonly", boom)
    conn = sqlite3.connect(tmp_path / "other.db")
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        wal.apply_database_pragmas(conn, db_label="other.db", default_wal_autocheckpoint=4000)
        assert conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == 4000
    finally:
        conn.close()


def test_wal_is_not_copied_back_on_every_commit_burst(tmp_path, config) -> None:
    """After 700 one-row commits the WAL still holds them: nothing checkpointed them early."""
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        for i in range(700):
            db._execute_write(lambda conn, _i=i: conn.execute(
                "INSERT INTO sessions (id, source, started_at) VALUES (?, 'test', ?)", (f"s{_i}", float(_i))))
        busy, log_frames, checkpointed = db._conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        assert log_frames > 1000, "SQLite's default cadence (1000 pages) would have reset the WAL before this"
        assert checkpointed == log_frames and busy == 0
    finally:
        db.close()
