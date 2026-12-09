"""Tests for worktree workspace teardown at task completion/archive.

Covers the ownership gap where kanban ``worktree`` workspaces were never
reaped by anything: ``_cleanup_workspace`` preserved them by design, the CLI
startup pruner explicitly skips ``t_*`` worktrees ("dispatcher-driven
lifecycle"), and ``kanban gc`` only swept scratch. A completed or archived
task's linked worktree is now removed when — and only when — it provably
holds no work: clean working tree and every commit reachable from a
remote-tracking ref. Any doubt preserves the worktree.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_workspace as kbw
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import worktree_ops

# The real detached delete, kept before the autouse fixture below swaps it for a synchronous one.
_REAL_DELETE_DETACHED = worktree_ops._delete_trash_detached


@pytest.fixture(autouse=True)
def _delete_trash_synchronously(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Run the trash delete inline so a test can assert the tree is gone; returns the paths
    it was asked to delete. The detach itself has its own tests."""
    deleted: list[Path] = []

    def inline(trash: Path) -> None:
        deleted.append(Path(trash))
        shutil.rmtree(trash, ignore_errors=True)

    monkeypatch.setattr(worktree_ops, "_delete_trash_detached", inline)
    # The real scan reads every process's cwd, which the suite's home-I/O guard refuses
    # (another process may sit in the real hermes home); the guard has its own test below.
    from hermes_cli import worktree_sweep

    monkeypatch.setattr(worktree_sweep, "live_process_pids", lambda *_a, **_k: {})
    return deleted


def _git(*args: str, cwd: str | None = None) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"
    return result.stdout


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A project repo with a remote whose history is fully pushed."""
    origin = tmp_path / "origin.git"
    _git("init", "--bare", str(origin))
    project = tmp_path / "project"
    _git("clone", str(origin), str(project))
    _git("-C", str(project), "config", "user.email", "t@example.com")
    _git("-C", str(project), "config", "user.name", "t")
    (project / "README.md").write_text("hello\n", encoding="utf-8")
    _git("-C", str(project), "add", "README.md")
    _git("-C", str(project), "commit", "-m", "init")
    _git("-C", str(project), "push", "origin", "HEAD")
    return project


def _make_worktree(repo: Path, task_id: str, branch: str | None = None) -> Path:
    target = repo / ".worktrees" / task_id
    kbw._ensure_git_worktree(repo, target, branch or f"wt/{task_id}")
    return target


def _branch_exists(repo: Path, branch: str) -> bool:
    out = _git("-C", str(repo), "branch", "--list", branch)
    return bool(out.strip())


# ---------------------------------------------------------------------------
# _cleanup_worktree_workspace unit behavior
# ---------------------------------------------------------------------------


def test_clean_pushed_worktree_removed(repo: Path) -> None:
    wt = _make_worktree(repo, "t_aaaa1111")
    kbw._cleanup_worktree_workspace("t_aaaa1111", str(wt))
    assert not wt.exists()
    # auto-generated task branch goes with it
    assert not _branch_exists(repo, "wt/t_aaaa1111")
    # main checkout untouched
    assert (repo / "README.md").exists()


def test_cleanup_leaves_a_worktree_cwd_before_removal(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows cannot remove a worktree that is the process's current directory."""
    wt = _make_worktree(repo, "t_cwd112425")
    real_rename = worktree_ops._rename_path

    def windows_rename(src: Path, dst: Path) -> None:
        if Path.cwd().is_relative_to(wt):
            raise PermissionError("Permission denied: current directory")
        real_rename(src, dst)

    monkeypatch.setattr(worktree_ops, "_rename_path", windows_rename)
    monkeypatch.chdir(wt)
    kbw._cleanup_worktree_workspace("t_cwd112425", str(wt))

    assert Path.cwd() == repo
    assert not wt.exists()


def test_cleanup_proceeds_when_cwd_was_deleted(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deferred parent cleanup (#33774) runs after the child's scratch cwd was
    rmtree'd; a dead cwd must not preserve a clean, pushed worktree."""
    wt = _make_worktree(repo, "t_deadcwd113073")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.chdir(scratch)
    scratch.rmdir()

    kbw._cleanup_worktree_workspace("t_deadcwd113073", str(wt))

    assert not wt.exists()
    assert not _branch_exists(repo, "wt/t_deadcwd113073")


def test_cleanup_retries_worktree_removal_once(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A brief Windows directory-handle delay gets one safe retry."""
    wt = _make_worktree(repo, "t_retry112425")
    real_rename = worktree_ops._rename_path
    attempts = 0

    def delayed_rename(src: Path, dst: Path) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise PermissionError("Permission denied: handle pending")
        real_rename(src, dst)

    monkeypatch.setattr(worktree_ops, "_rename_path", delayed_rename)
    monkeypatch.setattr(kbw.time, "sleep", lambda _delay: None)
    kbw._cleanup_worktree_workspace("t_retry112425", str(wt))

    assert attempts == 2
    assert not wt.exists()


def _registered(repo: Path, wt: Path) -> bool:
    out = _git("-C", str(repo), "worktree", "list", "--porcelain")
    return any(Path(line[len("worktree "):]).resolve() == wt.resolve()
               for line in out.splitlines() if line.startswith("worktree "))


def test_removal_interrupted_before_the_delete_never_leaves_a_partial_tree(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: ``git worktree remove`` killed by its 60 s timeout left a registered
    worktree missing tracked files (turbo.json, .husky/, ...) that the next card reused.

    The worktree is renamed away before anything is deleted, so even when the delete
    never runs (killed process) the path is free and nothing is half-deleted at it.
    """
    wt = _make_worktree(repo, "t_atomic0001")
    (wt / ".husky").mkdir()
    (wt / ".husky" / "pre-commit").write_text("hook\n", encoding="utf-8")
    _git("-C", str(wt), "add", ".husky/pre-commit")
    _git("-C", str(wt), "-c", "user.email=t@example.com", "-c", "user.name=t",
         "commit", "-m", "hooks")
    _git("-C", str(wt), "push", "origin", "HEAD:refs/heads/hooks")
    real_git = worktree_ops._git
    git_calls: list[tuple[str, ...]] = []

    def spy(args, cwd, timeout=10, **kwargs):
        git_calls.append(tuple(args))
        return real_git(args, cwd, timeout=timeout, **kwargs)

    monkeypatch.setattr(worktree_ops, "_git", spy)
    monkeypatch.setattr(worktree_ops, "_delete_trash_detached", lambda _t: None)  # the process died here
    kbw._cleanup_worktree_workspace("t_atomic0001", str(wt))

    assert ("worktree", "remove") not in [call[:2] for call in git_calls]
    assert not wt.exists() and not _registered(repo, wt)
    [trash] = list((repo / ".worktrees").glob(".reaper-trash-t_atomic0001-*"))
    assert (trash / ".husky" / "pre-commit").read_text(encoding="utf-8") == "hook\n"
    assert (trash / "README.md").exists()


def test_removal_deletes_the_renamed_tree(repo: Path) -> None:
    wt = _make_worktree(repo, "t_atomic0002")
    kbw._cleanup_worktree_workspace("t_atomic0002", str(wt))
    assert not wt.exists() and not _registered(repo, wt)
    assert list((repo / ".worktrees").glob(".reaper-trash-*")) == []


def test_locked_worktree_is_kept_whole_and_never_renamed(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lock is read BEFORE the rename: a locked tree must never sit under a trash name
    the reaper deletes on sight, not even briefly."""
    wt = _make_worktree(repo, "t_atomic0003")
    _git("-C", str(repo), "worktree", "lock", str(wt))
    renames: list[Path] = []
    monkeypatch.setattr(worktree_ops, "_rename_path", lambda src, dst: renames.append(src))
    kbw._cleanup_worktree_workspace("t_atomic0003", str(wt))
    assert renames == []
    assert (wt / "README.md").exists() and _registered(repo, wt)
    assert list((repo / ".worktrees").glob(".reaper-trash-*")) == []


def test_rename_failing_twice_keeps_the_tree_whole(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wt = _make_worktree(repo, "t_atomic0004")
    attempts: list[Path] = []

    def always_busy(src: Path, dst: Path) -> None:
        attempts.append(src)
        raise PermissionError("Permission denied: handle held")

    monkeypatch.setattr(worktree_ops, "_rename_path", always_busy)
    monkeypatch.setattr(worktree_ops.time, "sleep", lambda _d: None)
    why = worktree_ops.remove_worktree_atomically(str(repo), wt)
    assert why is not None and why.startswith("rename failed")
    assert len(attempts) == 2
    assert (wt / "README.md").exists() and _registered(repo, wt)
    assert list((repo / ".worktrees").glob(".reaper-trash-*")) == []


def _keep_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``git worktree prune`` a no-op so the renamed tree stays registered."""
    real_quiet = worktree_ops._git_quiet

    def no_prune(args, cwd, *a, **k):
        if list(args[:2]) == ["worktree", "prune"]:
            return None
        return real_quiet(args, cwd, *a, **k)

    monkeypatch.setattr(worktree_ops, "_git_quiet", no_prune)


def test_registration_surviving_prune_renames_the_tree_back(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wt = _make_worktree(repo, "t_atomic0005")
    _keep_registration(monkeypatch)
    why = worktree_ops.remove_worktree_atomically(str(repo), wt)
    assert why == "worktree is still registered after prune"
    assert (wt / "README.md").exists() and _registered(repo, wt)
    assert list((repo / ".worktrees").glob(".reaper-trash-*")) == []


def test_rename_back_failing_reports_where_the_tree_is(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wt = _make_worktree(repo, "t_atomic0006")
    _keep_registration(monkeypatch)
    real_rename = worktree_ops._rename_path
    calls = 0

    def second_fails(src: Path, dst: Path) -> None:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise PermissionError("Permission denied")
        real_rename(src, dst)

    monkeypatch.setattr(worktree_ops, "_rename_path", second_fails)
    why = worktree_ops.remove_worktree_atomically(str(repo), wt)
    [trash] = list((repo / ".worktrees").glob(".reaper-trash-t_atomic0006-*"))
    assert why is not None and "could not be restored" in why and str(trash) in why
    assert (trash / "README.md").exists()  # nothing deleted: the reaper/operator can recover it


def test_relist_failing_after_the_prune_says_the_tree_may_be_unregistered(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The prune succeeded but the re-list failed: the tree is restored, yet its registration
    may be gone. The result must not claim it is still registered, and must name the repair."""
    wt = _make_worktree(repo, "t_atomic0010")
    real_registry = worktree_ops._worktree_registry
    calls = 0

    def second_list_fails(root: str):
        nonlocal calls
        calls += 1
        return real_registry(root) if calls == 1 else None

    monkeypatch.setattr(worktree_ops, "_worktree_registry", second_list_fails)
    why = worktree_ops.remove_worktree_atomically(str(repo), wt)
    assert why is not None and "could not confirm the registration" in why
    assert "may no longer be registered" in why and f"git worktree repair {wt}" in why
    assert "still registered" not in why
    assert (wt / "README.md").exists()  # restored whole
    assert not _registered(repo, wt)  # the prune really did drop it
    assert list((repo / ".worktrees").glob(".reaper-trash-*")) == []


def test_symlink_to_a_linked_worktree_is_refused_before_any_rename(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The realpath of a symlink IS a registered worktree, but a rename would move the link,
    not the tree. Refuse it by name, touching nothing."""
    wt = _make_worktree(repo, "t_atomic0011")
    link = tmp_path / "link-to-wt"
    link.symlink_to(wt, target_is_directory=True)
    renames: list[Path] = []
    monkeypatch.setattr(worktree_ops, "_rename_path", lambda src, dst: renames.append(src))
    for force in (False, True):
        why = worktree_ops.remove_worktree_atomically(str(repo), link, force=force)
        assert why == f"worktree path is a symlink, pass its real path ({os.path.realpath(wt)})"
    assert renames == []
    assert link.is_symlink() and (wt / "README.md").exists() and _registered(repo, wt)


def test_trash_name_collision_never_reuses_an_existing_dir(
    repo: Path, _delete_trash_synchronously: list[Path]
) -> None:
    """``rename`` onto an EMPTY dir silently succeeds on POSIX; a taken name must be skipped."""
    wt = _make_worktree(repo, "t_atomic0007")
    now = int(time.time())
    decoys = []
    for stamp in range(now - 1, now + 5):  # every second the helper could stamp
        decoy = repo / ".worktrees" / f".reaper-trash-t_atomic0007-{stamp}"
        decoy.mkdir()
        (decoy / "keep.txt").write_text("someone else's trash\n", encoding="utf-8")
        decoys.append(decoy)
    assert worktree_ops.remove_worktree_atomically(str(repo), wt) is None
    assert not wt.exists() and not _registered(repo, wt)
    assert all((d / "keep.txt").exists() for d in decoys)
    [deleted] = _delete_trash_synchronously
    assert deleted not in decoys and deleted.name.startswith(".reaper-trash-t_atomic0007-")


def test_live_process_in_the_tree_keeps_it(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wt = _make_worktree(repo, "t_atomic0008")
    from hermes_cli import worktree_sweep

    seen: dict = {}

    def fake_pids(paths, exclude=()):
        seen["exclude"] = tuple(exclude)
        return {str(wt): [424242]}

    monkeypatch.setattr(worktree_sweep, "live_process_pids", fake_pids)
    kbw._cleanup_worktree_workspace("t_atomic0008", str(wt))
    assert (wt / "README.md").exists() and _registered(repo, wt)
    assert os.getpid() in seen["exclude"]  # our own worker process never counts as a user

    # Callers that already guarded (the sweep) skip the scan.
    assert worktree_ops.remove_worktree_atomically(str(repo), wt) is None
    assert not wt.exists()


def test_force_removes_a_dirty_tree_but_the_default_refuses(repo: Path) -> None:
    dirty = _make_worktree(repo, "t_atomic0009")
    (dirty / "wip.txt").write_text("unsaved\n", encoding="utf-8")
    assert worktree_ops.remove_worktree_atomically(str(repo), dirty) == "tree became dirty before removal"
    assert (dirty / "wip.txt").exists()
    # --force semantics (the sweep archived the work first): the dirty guard is waived.
    assert worktree_ops.remove_worktree_atomically(str(repo), dirty, force=True) is None
    assert not dirty.exists() and not _registered(repo, dirty)


def test_sweep_archive_then_remove_uses_the_atomic_rename(
    repo: Path, monkeypatch: pytest.MonkeyPatch, _delete_trash_synchronously: list[Path]
) -> None:
    """The host sweep broke fo-submit-non-api-service-resync on 12-09 through its own timed
    ``git worktree remove --force``; it now renames, and the dirty tree is archived first."""
    from hermes_cli.worktree_sweep import archive_then_remove

    wt = _make_worktree(repo, "lane-sweep0001")
    (wt / "wip.txt").write_text("archived, then removed\n", encoding="utf-8")
    real_git = worktree_ops._git
    calls: list[tuple[str, ...]] = []

    def spy(args, cwd, timeout=10, **kwargs):
        calls.append(tuple(args))
        return real_git(args, cwd, timeout=timeout, **kwargs)

    monkeypatch.setattr(worktree_ops, "_git", spy)
    ref, _kept, removed, why = archive_then_remove(
        str(repo), str(wt), reason="test", max_untracked_mb=1, unlock=False, keep_branch=True)
    assert removed and why is None and ref.startswith("refs/hermes/archive/")
    assert not wt.exists() and not _registered(repo, wt)
    assert ("worktree", "remove") not in [call[:2] for call in calls]
    assert [d.name.startswith(".reaper-trash-lane-sweep0001-") for d in _delete_trash_synchronously] == [True]


def test_complete_task_returns_before_the_delete_finishes(
    kanban_home: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The unbounded delete runs detached: ``kanban_complete`` only pays for the rename."""
    delete_started: list[Path] = []
    monkeypatch.setattr(worktree_ops, "_delete_trash_detached", delete_started.append)
    with kbc.connect_closing() as conn:
        tid, wt = _worktree_task(conn, repo)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
        assert kb.claim_task(conn, tid, claimer="worker") is not None
        assert kb.complete_task(conn, tid, summary="done")
    assert not wt.exists() and not _registered(repo, wt)
    [trash] = delete_started
    assert (trash / "README.md").exists()  # complete_task returned with the delete still pending


def test_detached_delete_removes_the_tree_off_the_callers_path(tmp_path: Path) -> None:
    trash = tmp_path / ".reaper-trash-big-1"
    (trash / "node_modules" / "dep").mkdir(parents=True)
    (trash / "node_modules" / "dep" / "index.js").write_text("x\n", encoding="utf-8")
    _REAL_DELETE_DETACHED(trash)
    deadline = time.monotonic() + 30
    while trash.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not trash.exists()


def test_detached_delete_falls_back_to_a_thread_when_it_cannot_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_spawn(*_a, **_k):
        raise OSError("cannot fork")

    monkeypatch.setattr(worktree_ops.subprocess, "Popen", no_spawn)
    trash = tmp_path / ".reaper-trash-big-2"
    (trash / "a").mkdir(parents=True)
    _REAL_DELETE_DETACHED(trash)
    deadline = time.monotonic() + 30
    while trash.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not trash.exists()


def test_no_caller_runs_a_timed_git_worktree_remove() -> None:
    """Every removal of a possibly big tree goes through ``remove_worktree_atomically``: a
    ``git worktree remove`` under a subprocess timeout is what half-deleted v2 trees.
    The dashboard's ``web_git.worktree_remove`` runs under a 30 s git timeout, so it goes
    through the helper too, as does the subagent's own scratch tree (a v2 parent's carries
    a big node_modules). No caller is exempt."""
    root = Path(__file__).resolve().parents[2]
    allowed: set[str] = set()
    offenders = []
    # The desktop app's local removal (apps/desktop/electron) runs git under a 30 s timeout too.
    desktop = [p for p in (root / "apps" / "desktop" / "electron").glob("*.ts") if ".test." not in p.name]
    for path in [root / "cli.py", *(root / "hermes_cli").glob("*.py"), *(root / "tools").glob("*.py"), *desktop]:
        rel = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8")
        if rel not in allowed and re.search(r"""["']worktree["'],\s*["']remove["']""", text):
            offenders.append(rel)
    assert offenders == []


def test_web_git_worktree_remove_is_atomic_and_keeps_dirty_trees(repo: Path) -> None:
    """The dashboard removal (30 s git timeout) renames first; a dirty tree is refused
    with the failure string unless forced, as ``git worktree remove`` did."""
    from hermes_cli import web_git

    wt = _make_worktree(repo, "t_webgit01")
    (wt / "wip.txt").write_text("uncommitted\n", encoding="utf-8")
    with pytest.raises(RuntimeError):
        web_git.worktree_remove(str(repo), str(wt), False)
    assert (wt / "wip.txt").exists()

    assert web_git.worktree_remove(str(repo), str(wt), True) == {"removed": str(wt)}
    assert not wt.exists()
    assert str(wt) not in _git("-C", str(repo), "worktree", "list", "--porcelain")


def test_web_git_worktree_remove_never_runs_timed_git_remove(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails on the old code: a timed ``git worktree remove`` through ``_git`` is the half-delete."""
    from hermes_cli import web_git

    wt = _make_worktree(repo, "t_webgit02")
    real_git = web_git._git

    def guard(cwd, args, *a, **k):
        assert args[:2] != ["worktree", "remove"], "timed git worktree remove"
        return real_git(cwd, args, *a, **k)

    monkeypatch.setattr(web_git, "_git", guard)
    web_git.worktree_remove(str(repo), str(wt), False)
    assert not wt.exists()


@pytest.mark.parametrize("force", [False, True])
def test_helper_refuses_paths_that_are_not_linked_worktrees(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force: bool
) -> None:
    """The dashboard hands in a user-supplied path. Plain ``git worktree remove`` refused a
    subdirectory of the main checkout, the main checkout and an unregistered dir ("is not a
    working tree"); the rename-first helper must too, never even renaming them."""
    from hermes_cli import web_git

    (repo / "sub").mkdir()
    (repo / "sub" / "f.txt").write_text("tracked\n", encoding="utf-8")
    _git("-C", str(repo), "add", "sub/f.txt")
    _git("-C", str(repo), "commit", "-m", "sub")
    stray = tmp_path / "stray"
    stray.mkdir()
    renames: list[Path] = []
    monkeypatch.setattr(worktree_ops, "_rename_path", lambda src, dst: renames.append(src))

    for path in (repo / "sub", repo, stray):
        failure = worktree_ops.remove_worktree_atomically(str(repo), path, force=force)
        assert failure and "not a linked worktree" in failure
        with pytest.raises(RuntimeError):
            web_git.worktree_remove(str(repo), str(path), force)
    assert renames == []
    assert (repo / "sub" / "f.txt").exists() and (repo / "README.md").exists() and stray.exists()
    assert _git("-C", str(repo), "status", "--porcelain").strip() == ""


def test_dirty_worktree_preserved(repo: Path) -> None:
    wt = _make_worktree(repo, "t_bbbb2222")
    (wt / "wip.txt").write_text("uncommitted\n", encoding="utf-8")
    kbw._cleanup_worktree_workspace("t_bbbb2222", str(wt))
    assert wt.is_dir()
    assert (wt / "wip.txt").exists()


def test_unpushed_commits_preserved(repo: Path) -> None:
    wt = _make_worktree(repo, "t_cccc3333")
    (wt / "work.txt").write_text("committed but not pushed\n", encoding="utf-8")
    _git("-C", str(wt), "add", "work.txt")
    _git("-C", str(wt), "commit", "-m", "local work")
    kbw._cleanup_worktree_workspace("t_cccc3333", str(wt))
    assert wt.is_dir()


def test_custom_branch_survives_worktree_removal(repo: Path) -> None:
    wt = _make_worktree(repo, "t_dddd4444", branch="feature/custom")
    kbw._cleanup_worktree_workspace("t_dddd4444", str(wt), "feature/custom")
    assert not wt.exists()
    # only auto-generated wt/* branches are deleted
    assert _branch_exists(repo, "feature/custom")


def test_main_checkout_never_removed(repo: Path) -> None:
    kbw._cleanup_worktree_workspace("t_eeee5555", str(repo))
    assert repo.is_dir()
    assert (repo / "README.md").exists()


def test_non_git_dir_preserved(tmp_path: Path) -> None:
    plain = tmp_path / "not-a-worktree"
    plain.mkdir()
    kbw._cleanup_worktree_workspace("t_ffff6666", str(plain))
    assert plain.is_dir()


def test_tree_dirtied_between_check_and_removal_preserved(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TOCTOU: a tree that becomes dirty after the pre-check is NOT removed.

    Simulates the race by making the pre-check see a clean tree while the
    tree is actually dirty when ``git worktree remove`` runs. Without
    ``--force``, git's own dirty guard re-verifies at removal time and the
    removal fails safe.
    """
    import cli

    wt = _make_worktree(repo, "t_gggg7777")
    (wt / "late-wip.txt").write_text("dirtied after the check\n", encoding="utf-8")
    # Pre-check lies (as if the file appeared just after it ran) — real git
    # must still refuse the removal.
    from hermes_cli import worktree_ops

    monkeypatch.setattr(worktree_ops, "_worktree_is_dirty", lambda _p, *_a, **_k: False)
    kbw._cleanup_worktree_workspace("t_gggg7777", str(wt))
    assert wt.is_dir()
    assert (wt / "late-wip.txt").exists()


# ---------------------------------------------------------------------------
# Lifecycle integration: complete / archive / deferred parents
# ---------------------------------------------------------------------------


def _worktree_task(conn, repo: Path, title: str = "wt-task") -> tuple[str, Path]:
    tid = kb.create_task(conn, title=title, assignee="worker")
    wt = _make_worktree(repo, tid)
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE tasks SET workspace_kind='worktree', workspace_path=?, "
            "branch_name=? WHERE id=?",
            (str(wt), f"wt/{tid}", tid),
        )
    return tid, wt


def test_complete_task_reaps_clean_worktree(kanban_home: Path, repo: Path) -> None:
    with kbc.connect_closing() as conn:
        tid, wt = _worktree_task(conn, repo)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
        assert kb.claim_task(conn, tid, claimer="worker") is not None
        assert kb.complete_task(conn, tid, summary="done")
    assert not wt.exists()
    assert not _branch_exists(repo, f"wt/{tid}")


def test_complete_task_preserves_dirty_worktree(kanban_home: Path, repo: Path) -> None:
    with kbc.connect_closing() as conn:
        tid, wt = _worktree_task(conn, repo)
        (wt / "wip.txt").write_text("unsaved\n", encoding="utf-8")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
        assert kb.claim_task(conn, tid, claimer="worker") is not None
        assert kb.complete_task(conn, tid, summary="done")
    assert wt.is_dir()
    assert (wt / "wip.txt").exists()


def test_archive_task_reaps_clean_worktree(kanban_home: Path, repo: Path) -> None:
    with kbc.connect_closing() as conn:
        tid, wt = _worktree_task(conn, repo)
        assert kb.archive_task(conn, tid)
    assert not wt.exists()


def test_parent_worktree_deferred_until_children_done(
    kanban_home: Path, repo: Path
) -> None:
    with kbc.connect_closing() as conn:
        parent, parent_wt = _worktree_task(conn, repo, title="parent")
        child = kb.create_task(conn, title="child", assignee="worker")
        kb.link_tasks(conn, parent, child)

        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (parent,))
        assert kb.claim_task(conn, parent, claimer="worker") is not None
        assert kb.complete_task(conn, parent, summary="parent done")
        # child still active -> parent worktree must survive for handoff
        assert parent_wt.is_dir()

        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (child,))
        assert kb.claim_task(conn, child, claimer="worker") is not None
        assert kb.complete_task(conn, child, summary="child done")
    # last child terminal -> deferred parent worktree reaped
    assert not parent_wt.exists()


def _running_scratch_parent(conn, title: str = "parent") -> tuple[str, Path]:
    tid = kb.create_task(conn, title=title)
    assert kb.claim_task(conn, tid) is not None  # -> running
    ws = Path(kbw.resolve_workspace(kb.get_task(conn, tid)))
    kbw.set_workspace_path(conn, tid, ws)
    return tid, ws


@pytest.mark.parametrize("live_status", ["running", "blocked", "review"])
def test_live_parent_scratch_survives_last_child_archived(
    kanban_home: Path, live_status: str
) -> None:
    """#133501: the deferred sweep must not reap a still-live parent's scratch.

    ``_try_cleanup_parent_workspaces`` (#33774) exists for a parent that is
    already terminal while children still need its handoff files. A parent
    still running/blocked/review owns its workspace until its own terminal
    transition, so archiving its last active child must not delete it.
    """
    with kbc.connect_closing() as conn:
        parent, ws = _running_scratch_parent(conn)
        (ws / "work.txt").write_text("in progress", encoding="utf-8")
        child = kb.create_task(conn, title="probe")
        kb.link_tasks(conn, parent, child)
        if live_status == "blocked":
            assert kb.block_task(conn, parent, reason="waiting")
        elif live_status == "review":
            assert kb.request_review(conn, parent, summary="please review", force=True)
        assert kb.archive_task(conn, child)
        assert kb.get_task(conn, parent).status == live_status
    assert (ws / "work.txt").is_file()


def test_live_parent_worktree_survives_last_child_archived(
    kanban_home: Path, repo: Path
) -> None:
    """#133501, worktree flavour: a running parent's clean linked worktree —
    its worker's cwd — must not be removed because a child got archived."""
    with kbc.connect_closing() as conn:
        parent, parent_wt = _worktree_task(conn, repo, title="live parent")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (parent,))
        assert kb.claim_task(conn, parent, claimer="worker") is not None
        child = kb.create_task(conn, title="probe")
        kb.link_tasks(conn, parent, child)
        assert kb.archive_task(conn, child)
        assert kb.get_task(conn, parent).status == "running"
    assert parent_wt.is_dir()


def test_terminal_scratch_parent_still_swept_after_last_child(
    kanban_home: Path,
) -> None:
    """#33774 unchanged by the #133501 guard: a parent that finished while a
    child was still active still gets its scratch reaped by the last child's
    completion."""
    with kbc.connect_closing() as conn:
        parent, ws = _running_scratch_parent(conn)
        (ws / "handoff.txt").write_text("x", encoding="utf-8")
        child = kb.create_task(conn, title="probe")
        kb.link_tasks(conn, parent, child)
        assert kb.complete_task(conn, parent, summary="parent done")
        assert ws.is_dir()  # live child still needs the handoff files
        assert kb.archive_task(conn, child)
    assert not ws.exists()
