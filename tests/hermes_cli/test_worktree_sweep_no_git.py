"""A ``.worktrees/<name>`` folder with no ``.git`` is never a worktree for the sweep.

Git run inside such a folder walks up and answers for the enclosing checkout (every sibling as
untracked: ~158k files on the v2 checkout), which cost 20-25 s of CPU per folder and described the
wrong tree. The sweep must run no git in it, keep it, and say why, in both sweep modes.
"""

import os
import subprocess
import time
from pathlib import Path

import pytest

from hermes_cli import worktree_ops, worktree_sweep


def _git(args, cwd):
    result = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=str(cwd),
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, f"git {args}: {result.stderr}"
    return result.stdout.strip()


def _make_repo(tmp_path, *, untracked: bool):
    """A repo whose ``.worktrees`` is NOT ignored (as on v2), holding a ``.git``-less folder."""
    repo = tmp_path / "repo"
    _git(["init", "-q", "-b", "main", str(repo)], tmp_path)
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    _git(["add", "-A"], repo)
    _git(["commit", "-qm", "init"], repo)
    orphan = repo / ".worktrees" / "old-lane"
    orphan.mkdir(parents=True)
    (orphan / "notes.md").write_text("unsaved work\n", encoding="utf-8")
    if not untracked:
        _git(["add", "-f", ".worktrees/old-lane/notes.md"], repo)
        _git(["commit", "-qm", "track it"], repo)
    stamp = time.time() - 500 * 3600
    for item in (orphan / "notes.md", orphan):
        os.utime(item, (stamp, stamp))
    return repo, orphan


@pytest.fixture
def git_calls(monkeypatch):
    """Working directories of every subprocess the sweep code starts."""
    calls: list[str] = []
    real_run, real_popen = subprocess.run, subprocess.Popen

    def run(cmd, *args, **kwargs):
        calls.append(str(kwargs.get("cwd") or os.getcwd()))
        return real_run(cmd, *args, **kwargs)

    class Popen(real_popen):
        def __init__(self, cmd, *args, **kwargs):
            calls.append(str(kwargs.get("cwd") or os.getcwd()))
            super().__init__(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", Popen)
    return calls


def _in(calls, folder):
    return [c for c in calls if c == str(folder) or c.startswith(str(folder) + os.sep)]


@pytest.mark.parametrize("untracked", [True, False], ids=["repo-with-untracked-file", "otherwise-clean-repo"])
def test_plan_sweep_keeps_a_folder_without_dot_git_and_runs_no_git_in_it(tmp_path, git_calls, monkeypatch, untracked):
    repo, orphan = _make_repo(tmp_path, untracked=untracked)
    # The host process scan reads other processes' cwd, which the test home guard refuses off Linux.
    monkeypatch.setattr(worktree_sweep, "live_process_pids", lambda *a, **k: {})
    settings = dict(worktree_sweep.sweep_settings(), archive_dirty=True)

    plan = worktree_sweep.plan_sweep(str(repo), max_age_hours=24, settings=settings)

    assert [(d.name, d.action) for d in plan] == [("old-lane", "skip-not-worktree")]
    assert "not a worktree" in plan[0].reason
    assert _in(git_calls, orphan) == []
    worktree_sweep.execute_plan(str(repo), plan, settings)
    assert (orphan / "notes.md").read_text(encoding="utf-8") == "unsaved work\n"


@pytest.mark.parametrize("untracked", [True, False], ids=["repo-with-untracked-file", "otherwise-clean-repo"])
def test_classic_prune_keeps_a_folder_without_dot_git_and_runs_no_git_in_it(tmp_path, git_calls, untracked):
    repo, orphan = _make_repo(tmp_path, untracked=untracked)

    candidates = worktree_ops._prune_candidates(repo / ".worktrees", 24, time.time())
    verdicts = worktree_ops._classify_prune_candidates(str(repo), candidates)
    preserved, kept = worktree_ops._reap_prune_verdicts(str(repo), verdicts, time.time())

    assert [v[3] for v in verdicts] == ["not-worktree"]
    assert preserved == ["old-lane (no .git of its own; not a worktree)"]
    assert _in(git_calls, orphan) == []
    assert (orphan / "notes.md").read_text(encoding="utf-8") == "unsaved work\n"


def test_a_real_dirty_worktree_keeps_its_verdict_and_activity_time(tmp_path):
    repo, _orphan = _make_repo(tmp_path, untracked=True)
    real = repo / ".worktrees" / "lane"
    _git(["worktree", "add", "-q", "-b", "wt/lane", str(real), "HEAD"], repo)
    (real / "deep" / "er").mkdir(parents=True)
    edited = real / "deep" / "er" / "x.py"
    edited.write_text("x\n", encoding="utf-8")
    stamp = time.time() - 300 * 3600
    for item in (edited, edited.parent, edited.parent.parent, real):
        os.utime(item, (stamp, stamp))
    git_dir = Path(_git(["rev-parse", "--absolute-git-dir"], real))
    for item in (git_dir / "HEAD", git_dir / "logs" / "HEAD"):
        os.utime(item, (stamp, stamp))

    (_entry, _m, _f, verdict, _l), = worktree_ops._classify_prune_candidates(
        str(repo), [(real, stamp, True)])

    assert verdict == "dirty"
    assert worktree_sweep._last_activity(str(real)) == pytest.approx(stamp, abs=1)


def test_last_activity_checks_each_folder_once_and_finds_a_deleted_subtree(tmp_path, monkeypatch):
    repo, _orphan = _make_repo(tmp_path, untracked=True)
    real = repo / ".worktrees" / "lane"
    _git(["worktree", "add", "-q", "-b", "wt/lane", str(real), "HEAD"], repo)
    bulk = real / "bulk"
    bulk.mkdir()
    for i in range(200):
        (bulk / f"f{i}.txt").write_text("x\n", encoding="utf-8")
    # A tracked subtree deleted on disk: only its surviving ancestor carries the unlink time.
    (real / "gone" / "sub").mkdir(parents=True)
    (real / "gone" / "sub" / "t.txt").write_text("t\n", encoding="utf-8")
    _git(["add", "gone"], real)
    _git(["commit", "-qm", "add gone"], real)
    (real / "gone" / "sub" / "t.txt").unlink()
    (real / "gone" / "sub").rmdir()
    fresh = time.time() - 10
    os.utime(real / "gone", (fresh, fresh))
    old = time.time() - 300 * 3600
    for item in [*bulk.iterdir(), bulk, real]:
        os.utime(item, (old, old))

    checked: list[Path] = []
    real_exists = Path.exists

    def counting_exists(self, *args, **kwargs):
        checked.append(self)
        return real_exists(self, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", counting_exists)
    activity = worktree_sweep._last_activity(str(real))

    assert checked.count(bulk) == 1
    assert len(set(checked)) == len(checked)
    assert activity >= fresh - 1  # the deleted subtree's surviving parent was stamped
