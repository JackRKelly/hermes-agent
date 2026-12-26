"""The clean-integrity-check stamp shares one full ``PRAGMA integrity_check``
between worker processes for an hour (``<db>.integrity.json``).

Real SQLite files and real subprocesses; the only stub is a counter around
``_probe_for_corruption`` (the full check)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_integrity_stamp as stamp

REPO_ROOT = Path(__file__).resolve().parents[2]

# Child process: connect once, print how many full checks it ran.
_CHILD = """
import sys
from pathlib import Path
from hermes_cli import kanban_db_connect as kbc
calls = []
real = kbc._probe_for_corruption
kbc._probe_for_corruption = lambda p: (calls.append(1), real(p))[1]
kbc.connect(db_path=Path(sys.argv[1])).close()
print(len(calls))
"""


@pytest.fixture
def full_checks(monkeypatch):
    """Counter of full integrity checks run in this process."""
    calls: list[Path] = []
    real = kbc._probe_for_corruption

    def counting(resolved):
        calls.append(resolved)
        return real(resolved)

    monkeypatch.setattr(kbc, "_probe_for_corruption", counting)
    return calls


def _reconnect(db_path: Path) -> None:
    """connect() as a brand-new process would: empty in-process cache."""
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kbc.connect(db_path=db_path).close()


@pytest.fixture
def stamped_db(tmp_path, full_checks):
    """A healthy board with a fresh stamp; counter reset afterwards."""
    db_path = tmp_path / "kanban.db"
    kb.init_db(db_path=db_path)
    _reconnect(db_path)  # first connect on an empty file skips the check; this one stamps
    assert stamp.stamp_path(db_path).exists()
    full_checks.clear()
    return db_path


def _rewrite_stamp(db_path: Path, **changes) -> None:
    path = stamp.stamp_path(db_path)
    data = json.loads(path.read_text())
    data.update(changes)
    path.write_text(json.dumps(data))


def test_second_process_skips_the_full_check(tmp_path):
    db_path = tmp_path / "kanban.db"
    kb.init_db(db_path=db_path)
    env = {**os.environ, "HERMES_HOME": str(tmp_path / "home"), "PYTHONPATH": str(REPO_ROOT)}

    def run() -> int:
        out = subprocess.run(
            [sys.executable, "-c", _CHILD, str(db_path)],
            capture_output=True, text=True, check=True, cwd=REPO_ROOT, env=env,
        )
        return int(out.stdout.strip().splitlines()[-1])

    assert [run(), run()] == [1, 0]


def test_fresh_stamp_skips_the_check(stamped_db, full_checks):
    _reconnect(stamped_db)
    assert full_checks == []


def _replace_file(db_path: Path) -> None:
    replacement = db_path.with_name("replacement.db")
    replacement.write_bytes(db_path.read_bytes())
    os.replace(replacement, db_path)


_BREAKAGES = {
    "missing": lambda db: stamp.stamp_path(db).unlink(),
    "unreadable": lambda db: stamp.stamp_path(db).write_text("{not json"),
    "old": lambda db: _rewrite_stamp(db, checked_at=time.time() - 3601),
    "future": lambda db: _rewrite_stamp(db, checked_at=time.time() + 600),
    "new_inode": _replace_file,
    "smaller": lambda db: _rewrite_stamp(db, size=db.stat().st_size + 4096),
}


@pytest.mark.parametrize("breakage", sorted(_BREAKAGES))
def test_every_other_case_runs_the_full_check(stamped_db, full_checks, breakage):
    _BREAKAGES[breakage](stamped_db)
    _reconnect(stamped_db)
    assert len(full_checks) == 1
    # A clean full check re-stamps, so the next start is cheap again.
    full_checks.clear()
    _reconnect(stamped_db)
    assert full_checks == []


def test_corrupt_board_is_quarantined_and_leaves_no_stamp(stamped_db):
    stamped_db_bytes = stamped_db.read_bytes()
    # Page garbage after the header, same inode and size: only a stale-able stamp could hide it.
    stamped_db.write_bytes(stamped_db_bytes[:100] + b"\xff" * (len(stamped_db_bytes) - 100))
    _rewrite_stamp(stamped_db, checked_at=time.time() - 3601)
    with pytest.raises(kbc.KanbanDbCorruptError):
        _reconnect(stamped_db)
    assert not stamp.stamp_path(stamped_db).exists()
    assert list(stamped_db.parent.glob("kanban.db.corrupt.*.bak"))


def test_index_only_error_is_repaired_then_stamped(tmp_path, full_checks, monkeypatch):
    from tests.hermes_cli.test_kanban_db_repair import _build_board_db, _corrupt_index

    db_path = tmp_path / "kanban.db"
    _build_board_db(db_path)
    _corrupt_index(db_path, "idx_tasks_status")
    assert not stamp.stamp_path(db_path).exists()

    writes: list[bool] = []
    real_write = stamp.write_stamp
    monkeypatch.setattr(
        stamp, "write_stamp",
        lambda p: (writes.append(len(_integrity(p)) == 1), real_write(p))[1],
    )
    _reconnect(db_path)
    assert writes == [True]  # stamped only once the file re-checked clean
    assert stamp.stamp_is_fresh(db_path.resolve())


def _integrity(db_path: Path) -> list[str]:
    import sqlite3

    conn = sqlite3.connect(db_path)
    try:
        return [r[0] for r in conn.execute("PRAGMA integrity_check").fetchall()]
    finally:
        conn.close()


def test_repair_db_ignores_a_fresh_stamp_and_runs_the_full_check(stamped_db, full_checks):
    assert kbc.repair_db(stamped_db).status == "ok"
    assert len(full_checks) == 1

    full_checks.clear()
    from tests.hermes_cli.test_kanban_db_repair import _build_board_db, _corrupt_index

    damaged = stamped_db.with_name("damaged" ) / "kanban.db"
    damaged.parent.mkdir()
    _build_board_db(damaged)
    _corrupt_index(damaged, "idx_tasks_status")
    stamp.write_stamp(damaged.resolve())  # a fresh stamp that wrongly vouches for the damaged file
    assert stamp.stamp_is_fresh(damaged.resolve())
    assert kbc.repair_db(damaged).status == "repaired"
    assert len(full_checks) == 1


def test_repair_db_drops_the_stamp_on_unrepairable_damage(tmp_path, full_checks):
    # A board that still opens but has table-page damage REINDEX cannot fix.
    import sqlite3

    from tests.hermes_cli.test_kanban_db_repair import _build_board_db

    db_path = tmp_path / "kanban.db"
    _build_board_db(db_path, tasks=200)
    conn = sqlite3.connect(db_path)
    root = conn.execute("SELECT rootpage FROM sqlite_master WHERE name='tasks'").fetchone()[0]
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    conn.close()
    data = bytearray(db_path.read_bytes())
    start = (root - 1) * page_size
    data[start + 12 : start + 14] = b"\xff\xf0"  # interior-page cell pointer lands outside the page
    db_path.write_bytes(bytes(data))
    resolved = db_path.resolve()
    stamp.write_stamp(resolved)  # fresh stamp that wrongly vouches for the damaged file
    assert stamp.stamp_is_fresh(resolved)

    result = kbc.repair_db(db_path)
    assert result.messages and result.status == "corrupt"  # opened, so not the refuse-to-open path
    assert not stamp.stamp_path(resolved).exists()


def test_repair_db_drops_the_stamp_on_corruption(stamped_db):
    stamped_db.write_bytes(stamped_db.read_bytes()[:100] + b"\xff" * 8192)
    _rewrite_stamp(stamped_db, size=0)
    assert kbc.repair_db(stamped_db).status == "corrupt"
    assert not stamp.stamp_path(stamped_db).exists()


def test_failed_stamp_write_never_fails_connect(tmp_path, monkeypatch):
    db_path = tmp_path / "kanban.db"
    kb.init_db(db_path=db_path)

    def refuse(self, *a, **kw):
        raise PermissionError("read-only directory")

    monkeypatch.setattr(Path, "write_text", refuse)
    _reconnect(db_path)  # must not raise
    monkeypatch.undo()
    assert not stamp.stamp_path(db_path).exists()
    assert not list(tmp_path.glob("*.tmp"))
