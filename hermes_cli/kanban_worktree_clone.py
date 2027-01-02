"""New kanban worktrees cloned from a reference tree instead of rewritten file by file.

``git worktree add`` of a big repository writes every file again (v2: 1.3 GB, 19k files, per card).
On APFS a file can share its data blocks with another file (``clonefile(2)``), so a new worktree
is made by cloning the top-level entries of one clean reference worktree (it holds only tracked
files) and letting Git move only the difference between the reference commit and the card's commit.

The gateway supplies the hardened Git environment to an isolated interpreter for both cloning
and seeding: per-file stats and ls-files parsing must not compete for its Python lock. Share
within 1,000 changed files, otherwise refresh only to the repository base for cards near it.

Layout, all inside the repository's common git dir (so ``.worktrees/`` sweepers never see it):

    <common>/hermes-reference/tree      the reference worktree (detached HEAD, no card works here)
    <common>/hermes-reference/ready     the commit the reference holds; absent while it is unusable
    <common>/hermes-reference/lock      flock file: cards hold it shared, a refresh holds it exclusive
    <common>/hermes-reference/staging/  half-built card trees (each with a <name>.lock held by its
                                        builder); moved into place only when whole

Every problem makes :func:`clone_from_reference` return False and leave nothing behind, and the
caller runs today's ``git worktree add``. A card never gets a half-made tree: the clone is built
in ``staging/`` and appears at its path with one ``git worktree move`` (a rename) after a clean
``git status`` check.
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.util
import logging
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Iterator, Optional

from hermes_cli import git_index_restat as git_restat

logger = logging.getLogger(__name__)

REFERENCE_DIRNAME = "hermes-reference"
# Checkout cost follows changed paths, not the number of commits.
MAX_CHANGED_FILES = 1000
# Short: a card that cannot get the reference quickly falls back to a normal checkout.
LOCK_WAIT_SECONDS = 10.0
# Below ``kanban_db_workspace.WORKTREE_ADD_TIMEOUT`` so the fallback checkout still fits the claim.
CLONE_DEADLINE_SECONDS = 150.0
# Cleanup after a failed or timed-out clone runs outside the clone's deadline, with its own budget.
CLEANUP_SECONDS = 60.0
# The disk janitor skips a worktree holding this untracked file (its documented opt-out) instead of
# sparse-checking it out, which would make the reference "not pristine" and force a full checkout.
KEEP_FULL_MARKER = ".keep-full-checkout"
_CLONE_NOFOLLOW = 0x0001  # clonefile(2): clone a symlink itself, never its target
_GITLINK_MODE = "160000"


class CloneUnavailable(Exception):
    """The reference cannot be used right now (expected; the caller falls back quietly)."""


class CloneFailed(Exception):
    """A step failed or a check did not hold (unexpected; the caller falls back and we log it)."""


def is_reference_path(path: str | os.PathLike[str]) -> bool:
    """True for the reference tree or a staging tree: dispatcher-owned, never a card's worktree."""
    return f"{os.sep}.git{os.sep}{REFERENCE_DIRNAME}{os.sep}" in str(path) + os.sep


def _clonefile():
    """libc ``clonefile`` or None when this platform has none."""
    if sys.platform != "darwin":
        return None
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    return getattr(libc, "clonefile", None)


def _clone_file(src: str, dst: str) -> None:
    """Make *dst* share *src*'s data; mode, symlink-ness and mtime come along. Raises OSError."""
    func = _clonefile()
    if func is None:
        raise OSError("clonefile is not available")
    if func(os.fsencode(src), os.fsencode(dst), _CLONE_NOFOLLOW) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), src)


class _Git:
    """``git -C <cwd>`` under the repo's hardened environment and one overall deadline."""

    def __init__(self, env: dict, deadline: float) -> None:
        self.env = {**env, "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"}
        self.deadline = deadline

    def for_cleanup(self) -> _Git:
        """Same environment, new deadline: cleanup must still run when the clone used up its own."""
        return _Git(self.env, time.monotonic() + CLEANUP_SECONDS)

    def __call__(self, cwd: Path | str, *args: str, config: tuple[str, ...] = (), check: bool = True) -> str:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise CloneFailed("clone deadline exceeded")
        cmd = ["git", "-C", str(cwd)]
        for item in config:
            cmd += ["-c", item]
        try:
            done = subprocess.run(
                [*cmd, *args], capture_output=True, text=True, encoding="utf-8", errors="surrogateescape",
                timeout=min(remaining, 120), stdin=subprocess.DEVNULL, env=self.env, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise CloneFailed(f"git {args[0]} timed out") from exc
        if check and done.returncode:
            raise CloneFailed(f"git {args[0]} failed: {done.stderr.strip()[:300]}")
        return done.stdout if check else f"{done.returncode}\n{done.stdout}"


@contextlib.contextmanager
def _locked(lock_file: Path, *, exclusive: bool, wait: Optional[float] = None) -> Iterator[bool]:
    """Hold *lock_file* shared or exclusive; yields False when it could not be had within *wait*.

    ``flock`` locks belong to the open file description, so two threads of one process exclude
    each other as two processes do.
    """
    import fcntl

    fd = os.open(lock_file, os.O_RDWR | os.O_CREAT, 0o600)
    got = False
    try:
        end = time.monotonic() + (LOCK_WAIT_SECONDS if wait is None else wait)
        while True:
            try:
                fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                got = True
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    break
                time.sleep(0.05)
        yield got
    finally:
        if got:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _same_volume(a: Path, b: Path) -> bool:
    """The final rename into place only works within one volume (and clones need it too)."""
    return os.stat(a).st_dev == os.stat(b).st_dev


def _marker(refdir: Path) -> Path:
    return refdir / "ready"


def _read_marker(refdir: Path) -> Optional[str]:
    try:
        return _marker(refdir).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _write_marker(refdir: Path, commit: str) -> None:
    tmp = refdir / f"ready.{uuid.uuid4().hex[:8]}"
    tmp.write_text(commit + "\n", encoding="utf-8")
    os.replace(tmp, _marker(refdir))


def _pristine(git: _Git, tree: Path) -> bool:
    """True when *tree* holds exactly its index: no edit, untracked or ignored file (except the
    janitor opt-out marker), and no skip-worktree or assume-unchanged entry (those hide edits from
    ``status``)."""
    status = git(tree, "status", "--porcelain", "--untracked-files=all", "--ignored")
    if any(line[3:] != KEEP_FULL_MARKER for line in status.splitlines()):
        return False
    return all(line.startswith("H ") for line in git(tree, "ls-files", "-v").splitlines())


def _ready_commit(git: _Git, refdir: Path) -> Optional[str]:
    """The reference's commit when it is whole and clean, else None.

    The marker is removed before a refresh starts and written after it verified, so a refresh that
    died halfway leaves no marker; the HEAD comparison also catches anything else moving the tree.
    """
    tree = refdir / "tree"
    marked = _read_marker(refdir)
    if marked is None or not (tree / ".git").exists():
        return None
    try:
        if git(tree, "rev-parse", "HEAD").strip() != marked or not _pristine(git, tree):
            return None
    except CloneFailed:
        return None
    return marked


def _populate(git: _Git, src: Path, dst: Path) -> None:
    """Fill the empty (``--no-checkout``) worktree *dst* from the clean tree *src*.

    1. ``clonefile`` each top-level entry of *src* once, except ``.git`` and the janitor marker. A
       directory clone shares everything under it, so this is ~0.5 s for 19k files where one
       clone per file took 5-12 s. *src* is proven to hold only tracked files (never
       ``node_modules``, ``.env`` or build output), so only those arrive;
    2. copy *src*'s index with each entry's stat data replaced by the clone's own ``lstat``
       (:mod:`hermes_cli.git_index_restat`), so Git has nothing to hash. A plain copy of *src*'s
       index does not work: it carries *src*'s inodes and ctimes, Git then distrusts every file
       and ``reset --hard`` rewrites all of them, the write we avoid. An index that module
       refuses (another version, ``skipHash``, split or sparse index, damage) gets
       ``reset --mixed`` instead: it hashes every file once, slower and still correct;
    3. ``reset --hard`` rewrites only the files that differ between the two commits, ``clean``
       removes what the newer commit deleted or ignores, and ``status`` must then be empty.

    Known cost: Apple's man page discourages ``clonefile`` on a directory. While one runs, other
    processes' small writes on the volume wait, at most 0.26 s in three runs (0.02-0.05 s with
    per-file clones), once per new worktree. ``copyfile(3)``, which Apple suggests, was not
    measured; it is expected to clone file by file and be slow again.
    """
    if any(entry.startswith(_GITLINK_MODE) for entry in git(src, "ls-files", "-z", "--stage").split("\0")):
        raise CloneFailed("repository has submodules")
    for entry in os.scandir(src):
        if entry.name not in (".git", KEEP_FULL_MARKER):
            _clone_file(entry.path, str(dst / entry.name))
    try:
        git_restat.restat_file(_index_path(git, src), _index_path(git, dst), dst)
    except git_restat.IndexUnsupported as exc:
        logger.info("index of the reference not reusable (%s); hashing with reset --mixed", exc)
        git(dst, "reset", "-q", "--mixed")
    git(dst, "reset", "-q", "--hard")
    git(dst, "clean", "-fdxq")
    if not _pristine(git, dst):
        raise CloneFailed("new tree is not clean")


def _index_path(git: _Git, tree: Path) -> Path:
    """The index file of the worktree *tree* (a linked worktree keeps it outside the tree)."""
    return Path(git(tree, "rev-parse", "--path-format=absolute", "--git-path", "index").strip())


def _remove_tree(root: Path, path: Path, git: Optional[_Git] = None) -> None:
    """Delete one of our own staging/reference trees and forget its registration."""
    shutil.rmtree(path, ignore_errors=True)
    subprocess.run(["git", "-C", str(root), "worktree", "prune"], capture_output=True, timeout=60,
                   stdin=subprocess.DEVNULL, check=False, env=git.env if git else None)


@contextlib.contextmanager
def _staging_slot(refdir: Path, name: str) -> Iterator[Path]:
    """A staging path whose builder holds ``<name>.lock`` until it is done.

    The kernel drops the flock when the builder dies, so :func:`_reap_dead_staging` can tell a live
    build from an abandoned one without pids or ages. The lock is taken before the directory exists.
    """
    import fcntl

    staging = refdir / "staging"
    staging.mkdir(exist_ok=True)
    lock = staging / f"{name}.lock"
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the name is new: nobody else holds it
        yield staging / name
    finally:
        with contextlib.suppress(OSError):
            lock.unlink()
        os.close(fd)


def _reap_dead_staging(root: Path, refdir: Path, git: _Git) -> None:
    """Remove staging trees whose builder died (killed mid-copy, e.g. by a gateway restart).

    Such a tree stays registered and keeps its card's branch checked out, so a retry (clone or
    normal checkout) would fail until it is gone. A live builder holds its ``.lock``: skipped.
    """
    import fcntl

    staging = refdir / "staging"
    if not staging.is_dir():
        return
    for entry in list(staging.iterdir()):
        if entry.suffix == ".lock" or not entry.is_dir():
            continue
        lock = staging / f"{entry.name}.lock"
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue  # a live builder
            _remove_tree(root, entry, git.for_cleanup())
            with contextlib.suppress(OSError):
                lock.unlink()
        finally:
            os.close(fd)


def _prepare(root: Path, env: dict, deadline_s: float = CLONE_DEADLINE_SECONDS) -> tuple[_Git, Path]:
    """Use the environment already hardened by the gateway, never load its config here."""
    git = _Git(env, time.monotonic() + deadline_s)
    common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    refdir = common / REFERENCE_DIRNAME
    refdir.mkdir(exist_ok=True)
    return git, refdir


def _near(git: _Git, root: Path, left: str, right: str) -> bool:
    """Count paths including renames as delete + add. Missing commits are never close."""
    out = git(root, "diff-tree", "-r", "--name-only", "--no-renames", "-z", "--end-of-options",
              left, right, "--", check=False)
    rc, _, paths = out.partition("\n")
    return rc == "0" and paths.count("\0") <= MAX_CHANGED_FILES


def _refresh(git: _Git, refdir: Path, base: str, wanted: str) -> None:
    """Move the reference to the base in place, under the exclusive lock.

    The marker goes first and returns last, so a crash or a failed step leaves a reference that
    :func:`_ready_commit` rejects; the next card falls back and :func:`seed_reference` rebuilds it.
    """
    tree = refdir / "tree"
    with _locked(refdir / "lock", exclusive=True) as got:
        if not got:
            raise CloneUnavailable("reference is in use; not refreshing now")
        current = _ready_commit(git, refdir)
        if current is None:
            # An invalid marker (including a missing object) must not block reseeding.
            _marker(refdir).unlink(missing_ok=True)
            raise CloneUnavailable("reference missing, dirty or half-refreshed")
        if _near(git, tree, current, wanted):
            return  # another card refreshed it while we waited
        _marker(refdir).unlink(missing_ok=True)
        git(tree, "reset", "-q", "--hard", base)
        git(tree, "clean", "-fdxq")
        if not _pristine(git, tree):
            raise CloneFailed("refreshed reference is not clean")
        (tree / KEEP_FULL_MARKER).touch()  # after ``clean``, which removes it
        _write_marker(refdir, git(tree, "rev-parse", "HEAD").strip())


def clone_from_reference(root: Path, target: Path, branch: str, branch_exists: bool,
                         start: str, env: dict) -> bool:
    """Create the linked worktree *target* for *branch* by cloning the reference -> True, or False
    when the caller must run a normal ``git worktree add`` (nothing is left behind either way).

    *branch* is created from *start* (``HEAD`` of *root*, or the configured base commit) unless
    *branch_exists*, exactly like the normal path.

    Why two cards at once, or a refresh during a copy, cannot mix trees: a copy holds the
    reference's lock *shared* from the clean check to the last read of it; a refresh needs it
    *exclusive* and gives up (the card then falls back) rather than wait for it. Cards never write
    to the reference. As a belt against a process that ignores the lock, the marker and HEAD are
    compared again after the copy.
    """
    try:
        git, refdir = _prepare(root, env)
        _reap_dead_staging(root, refdir, git)  # first: a dead tree still holds its card's branch
        return _clone(git, root, refdir, target, branch, branch_exists, start)
    except CloneUnavailable as exc:
        logger.info("worktree clone skipped for %s: %s", target.name, exc)
    except (CloneFailed, OSError, ValueError, subprocess.SubprocessError) as exc:
        logger.warning("worktree clone failed for %s, using a normal checkout: %s", target.name, exc)
    return False


def _clone(git: _Git, root: Path, refdir: Path, target: Path, branch: str, branch_exists: bool,
           start: str) -> bool:
    tree = refdir / "tree"
    if not tree.is_dir():
        raise CloneUnavailable("no reference yet")
    target.parent.mkdir(parents=True, exist_ok=True)
    if not _same_volume(refdir, target.parent):
        raise CloneUnavailable("reference is on another volume")
    if os.path.lexists(target):
        raise CloneUnavailable("target path already exists")  # the normal path reports it, cheaply
    base = git(root, "rev-parse", "--verify", start).strip()
    wanted = git(root, "rev-parse", "--verify", branch).strip() if branch_exists else base
    for attempt in range(2):
        with _locked(refdir / "lock", exclusive=False) as got:
            if not got:
                raise CloneUnavailable("reference is being refreshed")
            ref_commit = _read_marker(refdir)
            if ref_commit is None:
                raise CloneUnavailable("reference missing, dirty or half-refreshed")
            if _near(git, root, ref_commit, wanted):
                if _ready_commit(git, refdir) != ref_commit:
                    raise CloneUnavailable("reference missing, dirty or half-refreshed")
                _materialize(git, root, refdir, target, branch, branch_exists, ref_commit, wanted)
                return True
        if attempt:
            break
        if wanted != base and not _near(git, root, base, wanted):
            raise CloneUnavailable("branch too far from reference and base")
        _refresh(git, refdir, base, wanted)
    raise CloneUnavailable("reference still far behind after refresh")


def _materialize(git: _Git, root: Path, refdir: Path, target: Path, branch: str,
                 branch_exists: bool, ref_commit: str, wanted: str) -> None:
    """Build the card tree in ``staging/`` and rename it to *target*; caller holds the shared lock."""
    tree = refdir / "tree"
    with _staging_slot(refdir, f"{target.name}.{uuid.uuid4().hex[:8]}") as staging:
        args = [str(staging), branch] if branch_exists else ["-b", branch, str(staging), wanted]
        try:
            git(root, "worktree", "add", "--no-checkout", *args)
            _populate(git, tree, staging)
            if _read_marker(refdir) != ref_commit or git(tree, "rev-parse", "HEAD").strip() != ref_commit:
                raise CloneFailed("reference changed during the copy")
            if os.path.lexists(target):
                raise CloneFailed(f"{target} appeared during the copy")
            git(root, "worktree", "move", str(staging), str(target))
        except BaseException:
            tidy = git.for_cleanup()  # the clone's own deadline may be spent; cleanup must still run
            _remove_tree(root, staging, tidy)
            if not branch_exists:
                tidy(root, "branch", "-D", branch, check=False)  # only ever the branch we just made
            raise


def seed_reference(root: Path, source: Path, start: str, env: dict) -> None:
    """Seed the base from a nearby clean card when no reference is usable.

    Cloning from it writes no data, so the first card of a repository pays its checkout once and the
    reference costs only a clone. Best effort: never raises, gives up at once if another process
    holds the lock.
    """
    try:
        git, refdir = _prepare(root, env)
        with _locked(refdir / "lock", exclusive=True, wait=0.0) as got:
            if not got:
                return
            source_commit = git(source, "rev-parse", "HEAD").strip()
            marked = _read_marker(refdir)
            if marked and not _near(git, root, marked, source_commit):
                return  # old branch: avoid even status and ls-files on the reference
            if _ready_commit(git, refdir) is not None:
                return
            commit = git(root, "rev-parse", "--verify", start).strip()
            if source_commit != commit and not _near(git, root, commit, source_commit):
                return
            _marker(refdir).unlink(missing_ok=True)
            _reap_dead_staging(root, refdir, git)
            if (refdir / "tree").exists():
                _remove_tree(root, refdir / "tree", git)
            if not _pristine(git, source):
                raise CloneUnavailable("source tree is not clean")
            with _staging_slot(refdir, f"tree.{uuid.uuid4().hex[:8]}") as building:
                try:
                    git(root, "worktree", "add", "--no-checkout", "--detach", str(building), commit)
                    _populate(git, source, building)
                    git(root, "worktree", "move", str(building), str(refdir / "tree"))
                except BaseException:
                    _remove_tree(root, building, git.for_cleanup())
                    raise
            (refdir / "tree" / KEEP_FULL_MARKER).touch()
            _write_marker(refdir, commit)
            logger.info("worktree reference seeded at %s", commit[:12])
    except CloneUnavailable as exc:
        logger.info("worktree reference not seeded: %s", exc)
    except (CloneFailed, OSError, ValueError, subprocess.SubprocessError) as exc:
        logger.warning("worktree reference not seeded: %s", exc)
