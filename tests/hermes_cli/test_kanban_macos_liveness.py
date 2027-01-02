"""The submitter watch must check a fresh process state each tick without forking ps."""

import subprocess
import sys

import psutil
import pytest

from hermes_cli.kanban_db_dispatch import _darwin_pid_alive, _pid_alive, _process_fingerprint, _worker_alive
from tests.waiting import wait_until


@pytest.mark.platforms("macos")
def test_pid_alive_without_ps(monkeypatch):
    def unexpected_run(*args, **kwargs):
        pytest.fail(f"unexpected subprocess: {args}")

    monkeypatch.setattr(subprocess, "run", unexpected_run)
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as child:
        assert _pid_alive(child.pid)
        fingerprint = _process_fingerprint(child.pid)
        assert fingerprint and _worker_alive(child.pid, fingerprint)
        assert child.stdin is not None
        child.stdin.close()
        # Don't poll or wait until we've observed the unreaped child.
        process = psutil.Process(child.pid)
        wait_until(lambda: process.status() == psutil.STATUS_ZOMBIE, timeout=5)
        # The gateway can reject a zombie before _pid_alive reaches the Darwin probe.
        assert not _darwin_pid_alive(child.pid)
        assert not _pid_alive(child.pid)
        child.wait()
        assert not _pid_alive(child.pid)


@pytest.mark.platforms("macos")
@pytest.mark.parametrize("missing", [False, True])
def test_pid_alive_falls_back_to_ps(monkeypatch, missing):
    import os

    def denied(self):
        raise psutil.AccessDenied(self.pid)

    if missing:
        monkeypatch.setitem(sys.modules, "psutil", None)
    else:
        monkeypatch.setattr(psutil.Process, "status", denied)
    # A visible but inaccessible process is live unless ps supplies zombie evidence.
    pid = os.getpid()
    assert _pid_alive(pid)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, "Z+"))
    assert not _darwin_pid_alive(pid)
    assert not _pid_alive(pid)
