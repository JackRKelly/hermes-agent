"""``remove_worktree_atomically`` must not run programs the repository configures.

With ``force=False`` the helper rechecks the tree with ``git status``, which refreshes the index
and so runs ``core.fsmonitor`` and the ``post-index-change`` hook. The kanban teardown and the
dashboard remove route reach that path unattended, so a hostile repo config would execute there.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

from hermes_cli import _subprocess_compat, worktree_ops


def _git(*args: str, cwd: Path) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"
    return result.stdout


def _script(path: Path, sentinel: Path) -> Path:
    path.write_text(f"#!/bin/sh\necho ran >> '{sentinel}'\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def armed_repo(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A repo with a clean linked worktree and fsmonitor, hooks and auto-gc all armed.

    Returns ``(repo, worktree, sentinel)``; any program the repo config starts appends to the
    sentinel file."""
    repo = tmp_path / "repo"
    repo.mkdir()
    sentinel = tmp_path / "sentinel"
    _git("init", "-q", cwd=repo)
    _git("config", "user.email", "t@example.com", cwd=repo)
    _git("config", "user.name", "t", cwd=repo)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git("add", "README.md", cwd=repo)
    _git("commit", "-q", "-m", "init", cwd=repo)
    wt = repo / ".worktrees" / "wt"
    _git("worktree", "add", "-q", "-b", "wt", str(wt), cwd=repo)
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    _script(hooks / "post-index-change", sentinel)
    _script(hooks / "pre-auto-gc", sentinel)
    _git("config", "core.fsmonitor", str(_script(tmp_path / "fsmonitor.sh", sentinel)), cwd=repo)
    _git("config", "core.hooksPath", str(hooks), cwd=repo)
    _git("config", "gc.auto", "1", cwd=repo)
    return repo, wt, sentinel


def test_unforced_removal_runs_no_repo_configured_program(armed_repo: tuple[Path, Path, Path]) -> None:
    repo, wt, sentinel = armed_repo
    assert worktree_ops.remove_worktree_atomically(str(repo), wt) is None
    assert not wt.exists()
    assert not sentinel.exists(), f"repo config ran a program: {sentinel.read_text()!r}"


def test_untrusted_filter_discovery_keeps_the_tree(
    armed_repo: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No hardened env means no way to run ``status`` safely: keep the tree, say why."""
    repo, wt, sentinel = armed_repo
    monkeypatch.setattr(_subprocess_compat, "noninteractive_repo_git_env", lambda *_a, **_k: None)
    why = worktree_ops.remove_worktree_atomically(str(repo), wt)
    assert why is not None and "keeping the tree" in why
    assert (wt / "README.md").exists()
    assert os.path.realpath(wt) in _git("worktree", "list", "--porcelain", cwd=repo)  # still registered
    assert not sentinel.exists()
