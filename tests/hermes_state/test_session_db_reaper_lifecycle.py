"""Lifecycle of the SessionDB reaper thread: start once, survive fork, stay silent at exit, close once.

Companion to ``test_session_db_del_takes_no_locks.py`` (the self-deadlock itself).
"""
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import hermes_state_reaper
from hermes_state import SessionDB
from tests.waiting import wait_until

REPO_ROOT = Path(__file__).resolve().parents[2]


def _run_python(script: str, tmp_path) -> subprocess.CompletedProcess:
    """A fresh interpreter on this checkout with a throwaway home (children sit outside the fixtures)."""
    env = {**os.environ, "HERMES_HOME": str(tmp_path / "home"), "PYTHONPATH": str(REPO_ROOT)}
    (tmp_path / "home").mkdir(exist_ok=True)
    return subprocess.run([sys.executable, "-c", script], cwd=REPO_ROOT, env=env,
                          capture_output=True, text=True, timeout=120)


def test_concurrent_construction_starts_exactly_one_reaper(monkeypatch):
    started: list[int] = []
    release = threading.Event()

    def fake_reaper():
        started.append(1)
        release.wait(30)

    monkeypatch.setattr(hermes_state_reaper, "_reap_forever", fake_reaper)
    monkeypatch.setattr(hermes_state_reaper, "_thread", None)  # restored afterwards: the real reaper lives on
    barrier = threading.Barrier(16)

    def construct():
        barrier.wait(10)
        hermes_state_reaper.ensure_reaper()

    threads = [threading.Thread(target=construct, name=f"construct-{i}") for i in range(16)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        wait_until(lambda: started, what="the reaper thread starting")
        assert started == [1]
    finally:
        release.set()


def test_a_forked_child_gets_its_own_queue_and_reaper(tmp_path):
    script = """
import os, sys
import hermes_state_reaper as r
r.ensure_reaper()
r._abandoned.put(object())          # a parent handle the child must never close
r_fd, w_fd = os.pipe()
pid = os.fork()
if pid == 0:
    ok = r._thread is None and r._abandoned.empty() and not r._start_lock.locked()
    r.ensure_reaper()
    ok = ok and r._thread is not None and r._thread.is_alive()
    os.write(w_fd, b"ok" if ok else b"bad")
    os._exit(0)
os.waitpid(pid, 0)
os.close(w_fd)
print(os.read(r_fd, 8).decode())
"""
    result = _run_python(script, tmp_path)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_a_start_lock_held_at_fork_does_not_block_the_child(tmp_path):
    script = """
import os, threading
import hermes_state_reaper as r
r._start_lock.acquire()             # another thread was mid-start when the fork happened
pid = os.fork()
if pid == 0:
    done = threading.Event()
    threading.Thread(target=lambda: (r.ensure_reaper(), done.set()), daemon=True).start()
    os._exit(0 if done.wait(10) else 1)
_, status = os.waitpid(pid, 0)
print(os.waitstatus_to_exitcode(status))
"""
    result = _run_python(script, tmp_path)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "0"


@pytest.mark.parametrize("mode", ["cycle", "queued"])
def test_unclosed_handles_at_real_interpreter_exit_are_silent(tmp_path, mode):
    script = f"""
from pathlib import Path
import hermes_state_reaper as r
from hermes_state import SessionDB
keep = []
for i in range(10):
    db = SessionDB(db_path=Path(r"{tmp_path}") / "exit-{{}}.db".format(i))
    if "{mode}" == "cycle":
        db._cycle = db              # only the cycle collector frees it
    else:
        r.abandon(db)               # already queued when the interpreter exits
        keep.append(db)
del db                              # cycles stay uncollected: the interpreter exits with them live
"""
    result = _run_python(script, tmp_path)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""


def test_double_close_and_close_after_abandon_are_safe(tmp_path):
    db = SessionDB(db_path=tmp_path / "state.db")
    closed = threading.Event()
    real_close = SessionDB.close

    def notify_close(self):
        real_close(self)
        closed.set()

    try:
        SessionDB.close = notify_close
        hermes_state_reaper.abandon(db)
        assert closed.wait(10), "the reaper never closed the abandoned handle"
    finally:
        SessionDB.close = real_close
    db.close()  # explicit close after the reaper closed it
    db.close()  # and again
    assert db._conn is None


def test_a_handle_closed_explicitly_is_not_queued_by_del(tmp_path, monkeypatch):
    queued = []
    monkeypatch.setattr(hermes_state_reaper, "abandon", queued.append)
    db = SessionDB(db_path=tmp_path / "state.db")
    db.close()
    del db
    assert queued == []
