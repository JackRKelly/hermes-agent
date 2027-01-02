"""Kanban worktrees cloned from the reference tree: same tree as a checkout, and every fallback."""
import fcntl
import os
import subprocess
import threading
from pathlib import Path

import psutil
import pytest

from hermes_cli import kanban_db_workspace as ws
from hermes_cli import kanban_worktree_clone as clone

# APFS file cloning exists only on macOS; elsewhere the module reports "unavailable".
pytestmark = pytest.mark.platforms("macos")


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True,
                          text=True, timeout=60).stdout.strip()


def commit(repo, message):
    git(repo, 'add', '-A')
    git(repo, 'commit', '-q', '-m', message)


def inline_copy(root, target, start, env, branch='', branch_exists=False):
    """Run the worker body here so the fault injections and Git/index spies actually run."""
    if branch:
        return clone.clone_from_reference(root, target, branch, branch_exists, start, env)
    clone.seed_reference(root, target, start, env)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(ws, 'run_copy', inline_copy)
    monkeypatch.setattr(psutil, 'process_iter', lambda *args: psutil.Process().children())
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', os.devnull)
    root = tmp_path.resolve() / 'repo'
    root.mkdir()
    git(root, 'init', '-q', '-b', 'main')
    git(root, 'config', 'user.name', 'Test')
    git(root, 'config', 'user.email', 'test@example.org')
    (root / '.gitignore').write_text('.worktrees/\nnode_modules/\n.env\n')
    (root / 'src').mkdir()
    (root / 'src' / 'a.txt').write_text('a\n')
    (root / 'src' / 'gone.txt').write_text('deleted later\n')
    (root / 'run.sh').write_text('#!/bin/sh\n')
    (root / 'run.sh').chmod(0o755)
    (root / 'plain.sh').write_text('#!/bin/sh\n')
    (root / 'link').symlink_to('src/a.txt')
    commit(root, 'base')
    return root


def advance(repo, extra=0):
    """Commits made after the reference: a deletion, mode flips, an edit, new files and a new symlink."""
    (repo / 'src' / 'gone.txt').unlink()
    (repo / 'plain.sh').chmod(0o755)
    (repo / 'run.sh').chmod(0o644)
    (repo / 'src' / 'a.txt').write_text('a changed\n')
    (repo / 'new').mkdir()
    (repo / 'new' / 'b.txt').write_text('b\n')
    (repo / 'link2').symlink_to('new/b.txt')
    commit(repo, 'advance')
    for n in range(extra):
        (repo / f'more{n}').write_text('x')
        commit(repo, f'more {n}')


def snapshot(tree):
    """path -> (kind, mode, content or link target) of everything outside ``.git``."""
    out = {}
    for path in sorted(Path(tree).rglob('*')):
        rel = path.relative_to(tree)
        if rel.parts[0] == '.git' or (path.is_dir() and not path.is_symlink()):
            continue
        if path.is_symlink():
            out[str(rel)] = ('link', os.readlink(path))
        else:
            out[str(rel)] = ('file', path.lstat().st_mode & 0o777, path.read_bytes())
    return out


def add(repo, name):
    target = repo / '.worktrees' / name
    ws._add_worktree(repo, target, name)
    return target


def oracle(repo, tmp_path):
    """A plain ``git worktree add`` of the same commit."""
    plain = tmp_path / 'oracle'
    git(repo, 'worktree', 'add', '-q', '--detach', str(plain), 'HEAD')
    return snapshot(plain)


def refdir_of(repo):
    return Path(git(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir')) / clone.REFERENCE_DIRNAME


@pytest.fixture
def reference(repo):
    add(repo, 'seed')  # the first add is a normal checkout and seeds the reference
    refdir = refdir_of(repo)
    assert clone._read_marker(refdir) == git(repo, 'rev-parse', 'HEAD')
    return refdir


def clone_used(monkeypatch):
    """A list that grows each time the clone path (not the normal checkout) builds a tree."""
    seen = []
    original = clone._materialize
    monkeypatch.setattr(clone, '_materialize', lambda *a, **k: seen.append(1) or original(*a, **k))
    return seen


def staging_left(refdir):
    staging = refdir / 'staging'
    return sorted(p.name for p in staging.iterdir()) if staging.exists() else []


def hold_lock(refdir, exclusive=True):
    """Hold the reference lock as another process would; call the result to release."""
    fd = os.open(refdir / 'lock', os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
    return lambda: (fcntl.flock(fd, fcntl.LOCK_UN), os.close(fd))


def test_clone_equals_normal_checkout(repo, reference, tmp_path, monkeypatch):
    advance(repo)
    used = clone_used(monkeypatch)
    card = add(repo, 'card')
    assert used, 'the clone path did not run'
    assert snapshot(card) == oracle(repo, tmp_path)
    assert git(card, 'status', '--porcelain', '--ignored') == ''
    assert git(card, 'rev-parse', 'HEAD') == git(repo, 'rev-parse', 'HEAD')
    assert git(card, 'branch', '--show-current') == 'card'
    assert not (card / 'src' / 'gone.txt').exists()
    assert os.access(card / 'plain.sh', os.X_OK) and not os.access(card / 'run.sh', os.X_OK)
    assert os.readlink(card / 'link2') == 'new/b.txt'
    assert staging_left(reference) == []
    assert 'locked' not in git(repo, 'worktree', 'list', '--porcelain')
    # work in the card never reaches the reference
    (card / 'src' / 'a.txt').write_text('card edit\n')
    commit(card, 'card work')
    assert (reference / 'tree' / 'src' / 'a.txt').read_text() == 'a\n'


def test_cloned_file_shares_data_with_the_reference(repo, reference, monkeypatch):
    (repo / 'big.bin').write_bytes(os.urandom(1 << 20))
    commit(repo, 'big')
    monkeypatch.setattr(clone, 'MAX_CHANGED_FILES', 0)  # one commit behind counts as far: refresh now
    tip = git(repo, 'rev-parse', 'HEAD')
    clone._refresh(clone._prepare(repo, dict(os.environ))[0], reference, tip, tip)
    monkeypatch.setattr(clone, 'MAX_CHANGED_FILES', 1000)
    card = add(repo, 'card')
    mine, theirs = card / 'big.bin', reference / 'tree' / 'big.bin'
    assert mine.read_bytes() == theirs.read_bytes()
    assert mine.stat().st_ino != theirs.stat().st_ino
    assert mine.stat().st_mtime_ns == theirs.stat().st_mtime_ns  # kept: this is what spares the rehash


def test_existing_branch(repo, reference, monkeypatch):
    git(repo, 'branch', 'topic')
    git(repo, 'switch', '-q', 'topic')
    advance(repo)
    git(repo, 'switch', '-q', 'main')
    used = clone_used(monkeypatch)
    card = add(repo, 'topic')
    assert used
    assert git(card, 'branch', '--show-current') == 'topic'
    assert git(card, 'rev-parse', 'HEAD') == git(repo, 'rev-parse', 'topic')
    assert (card / 'new' / 'b.txt').read_text() == 'b\n'
    assert git(card, 'status', '--porcelain') == ''


def test_only_tracked_files_arrive(repo, reference, monkeypatch):
    # Junk in the reference makes it unusable, so it is never copied; the next card rebuilds it clean.
    (reference / 'tree' / 'node_modules').mkdir()
    (reference / 'tree' / 'node_modules' / 'x.js').write_text('x')
    (reference / 'tree' / '.env').write_text('SECRET=1')
    used = clone_used(monkeypatch)
    card = add(repo, 'card')
    assert not used
    assert not (card / 'node_modules').exists() and not (card / '.env').exists()
    assert not (reference / 'tree' / '.env').exists()
    card2 = add(repo, 'card2')
    assert used and not (card2 / '.env').exists() and not (card2 / 'node_modules').exists()
    assert git(card2, 'status', '--porcelain', '--ignored') == ''


def stage_an_edit(repo, refdir):
    (refdir / 'tree' / 'src' / 'a.txt').write_text('dirty')
    git(refdir / 'tree', 'add', 'src/a.txt')


def move_head(repo, refdir):
    advance(repo)
    git(refdir / 'tree', 'checkout', '-q', '--detach', git(repo, 'rev-parse', 'HEAD'))


DAMAGES = {
    'edit': lambda repo, refdir: (refdir / 'tree' / 'src' / 'a.txt').write_text('dirty'),
    'untracked': lambda repo, refdir: (refdir / 'tree' / 'stray').write_text('x'),
    'staged': stage_an_edit,
    'marker-removed': lambda repo, refdir: clone._marker(refdir).unlink(),  # what a refresh that died halfway leaves
    'marker-stale': lambda repo, refdir: clone._write_marker(refdir, 'f' * 40),
    'head-moved': move_head,
}


@pytest.mark.parametrize('damage', DAMAGES)
def test_unusable_reference_falls_back_then_is_rebuilt(repo, reference, tmp_path, monkeypatch, damage):
    DAMAGES[damage](repo, reference)
    used = clone_used(monkeypatch)
    card = add(repo, 'card')
    assert not used
    assert snapshot(card) == oracle(repo, tmp_path)
    assert git(card, 'status', '--porcelain') == ''
    assert clone._ready_commit(clone._prepare(repo, dict(os.environ))[0], reference) == git(repo, 'rev-parse', 'HEAD')
    assert staging_left(reference) == []


def test_no_reference_yet(repo, monkeypatch):
    used = clone_used(monkeypatch)
    card = add(repo, 'first')
    assert not used
    assert git(card, 'status', '--porcelain') == ''
    refdir = refdir_of(repo)
    assert (refdir / 'tree' / '.git').exists()
    assert git(refdir / 'tree', 'branch', '--show-current') == ''  # detached: no card owns it
    assert not clone.is_reference_path(card) and clone.is_reference_path(refdir / 'tree')


def break_clone_file(refdir, monkeypatch):
    original, calls = clone._clone_file, []

    def flaky(src, dst):
        calls.append(src)
        if len(calls) == 3:
            raise OSError('Operation not supported')  # e.g. the volume is not APFS
        return original(src, dst)

    monkeypatch.setattr(clone, '_clone_file', flaky)


def break_populate(refdir, monkeypatch):
    monkeypatch.setattr(clone, '_populate', lambda *a: (_ for _ in ()).throw(clone.CloneFailed('boom')))


def break_move(refdir, monkeypatch):
    original_call = clone._Git.__call__

    def failing(self, cwd, *args, **kw):
        if args[:2] == ('worktree', 'move') and clone.REFERENCE_DIRNAME in args[2]:
            raise clone.CloneFailed('boom')
        return original_call(self, cwd, *args, **kw)

    monkeypatch.setattr(clone._Git, '__call__', failing)


def pretend_other_volume(refdir, monkeypatch):
    monkeypatch.setattr(clone, '_same_volume', lambda a, b: False)


def keep_lock_busy(refdir, monkeypatch):
    monkeypatch.setattr(clone, 'LOCK_WAIT_SECONDS', 0.2)
    return hold_lock(refdir)  # the test calls it to release


FAILURES = {'clone-file': break_clone_file, 'populate': break_populate, 'move': break_move,
            'volume': pretend_other_volume, 'lock': keep_lock_busy}


@pytest.mark.parametrize('failure', FAILURES)
def test_fallback_leaves_nothing_half_made(repo, reference, tmp_path, monkeypatch, failure):
    advance(repo)
    release = FAILURES[failure](reference, monkeypatch)
    used = clone_used(monkeypatch)
    try:
        card = add(repo, 'card')
    finally:
        if release:
            release()
    assert bool(used) == (failure not in ('volume', 'lock'))
    assert snapshot(card) == oracle(repo, tmp_path)
    assert git(card, 'status', '--porcelain') == ''
    assert git(card, 'branch', '--show-current') == 'card'
    assert staging_left(reference) == []
    assert clone.REFERENCE_DIRNAME + '/staging' not in git(repo, 'worktree', 'list', '--porcelain')


def test_failed_clone_keeps_an_existing_branch(repo, reference, monkeypatch):
    git(repo, 'branch', 'topic')
    tip = git(repo, 'rev-parse', 'topic')
    monkeypatch.setattr(clone, '_clone_file', lambda *a: (_ for _ in ()).throw(OSError('no')))
    add(repo, 'topic')
    assert git(repo, 'rev-parse', 'topic') == tip


def test_refresh_cannot_run_during_a_copy(repo, reference, tmp_path, monkeypatch):
    """A refresh needs the lock exclusively, so it never rewrites the reference under a copy."""
    old = git(repo, 'rev-parse', 'HEAD')
    advance(repo)
    in_copy, release = threading.Event(), threading.Event()
    original = clone._populate

    def slow(git_, src, dst):
        original(git_, src, dst)
        in_copy.set()
        assert release.wait(60)

    monkeypatch.setattr(clone, '_populate', slow)
    monkeypatch.setattr(clone, 'LOCK_WAIT_SECONDS', 0.3)
    runner = clone._prepare(repo, dict(os.environ))[0]
    result = {}
    worker = threading.Thread(target=lambda: result.update(card=add(repo, 'card')))
    worker.start()
    assert in_copy.wait(60)
    with pytest.raises(clone.CloneUnavailable):
        tip = git(repo, 'rev-parse', 'HEAD')
        clone._refresh(runner, reference, tip, tip)
    assert clone._read_marker(reference) == old
    assert git(reference / 'tree', 'rev-parse', 'HEAD') == old
    release.set()
    worker.join(120)
    assert snapshot(result['card']) == oracle(repo, tmp_path)
    assert git(result['card'], 'status', '--porcelain') == ''


def test_copy_does_not_start_during_a_refresh(repo, reference, tmp_path, monkeypatch):
    advance(repo)
    monkeypatch.setattr(clone, 'LOCK_WAIT_SECONDS', 0.2)
    release = hold_lock(reference)  # a refresh holds the lock exclusively
    used = clone_used(monkeypatch)
    try:
        card = add(repo, 'card')
    finally:
        release()
    assert not used
    assert snapshot(card) == oracle(repo, tmp_path)


def test_reference_changed_mid_copy_is_caught_without_the_lock(repo, reference, tmp_path, monkeypatch):
    advance(repo)
    original = clone._populate

    def interfering(git_, src, dst):
        original(git_, src, dst)
        clone._marker(reference).unlink()  # a writer that ignored the lock

    monkeypatch.setattr(clone, '_populate', interfering)
    card = add(repo, 'card')
    assert snapshot(card) == oracle(repo, tmp_path)
    assert staging_left(reference) == []


def test_two_cards_at_once_get_whole_trees(repo, reference, tmp_path):
    advance(repo)
    results, errors = {}, []

    def run(name):
        try:
            results[name] = add(repo, name)
        except Exception as exc:  # reported by the assert below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(n,)) for n in ('one', 'two')]
    [t.start() for t in threads]
    [t.join(180) for t in threads]
    assert not errors
    expected = oracle(repo, tmp_path)
    for name, tree in results.items():
        assert snapshot(tree) == expected
        assert git(tree, 'status', '--porcelain') == ''
        assert git(tree, 'branch', '--show-current') == name
    assert staging_left(reference) == []


def test_far_behind_reference_is_refreshed_first(repo, reference, tmp_path, monkeypatch):
    monkeypatch.setattr(clone, 'MAX_CHANGED_FILES', 1)
    advance(repo, extra=3)
    used = clone_used(monkeypatch)
    card = add(repo, 'card')
    assert used
    assert clone._read_marker(reference) == git(repo, 'rev-parse', 'HEAD')
    assert snapshot(card) == oracle(repo, tmp_path)
    assert staging_left(reference) == []


def test_failed_refresh_leaves_an_unusable_reference_and_a_normal_card(repo, reference, tmp_path, monkeypatch):
    monkeypatch.setattr(clone, 'MAX_CHANGED_FILES', 1)
    advance(repo, extra=3)
    original = clone._Git.__call__

    def failing(self, cwd, *args, **kw):
        if args[:2] == ('reset', '-q') and str(cwd).endswith(clone.REFERENCE_DIRNAME + '/tree'):
            raise clone.CloneFailed('boom')
        return original(self, cwd, *args, **kw)

    monkeypatch.setattr(clone._Git, '__call__', failing)
    used = clone_used(monkeypatch)
    card = add(repo, 'card')
    assert not used
    assert snapshot(card) == oracle(repo, tmp_path)
    monkeypatch.setattr(clone._Git, '__call__', original)
    # the card's own checkout seeded a usable reference again
    assert clone._ready_commit(clone._prepare(repo, dict(os.environ))[0], reference) == git(repo, 'rev-parse', 'HEAD')


def test_sweepers_leave_the_reference_alone(repo, reference):
    from hermes_cli import worktree_gc, worktree_sweep

    card = add(repo, 'hermes-aaaa1111')
    os.utime(card, (1, 1))
    plan = worktree_sweep.plan_sweep(str(repo), max_age_hours=1)
    assert plan and all(clone.REFERENCE_DIRNAME not in d.path for d in plan)
    assert all(clone.REFERENCE_DIRNAME not in r.path for r in worktree_gc.audit_worktrees(str(repo)))
    assert worktree_gc.audit_external_trees(str(repo)) == []
    assert worktree_gc.prune_missing_registrations(str(repo)) == []
    worktree_sweep.execute_plan(str(repo), plan, worktree_sweep.sweep_settings())
    assert (reference / 'tree' / '.git').exists()
    git(repo, 'worktree', 'prune')
    assert clone._ready_commit(clone._prepare(repo, dict(os.environ))[0], reference) == git(repo, 'rev-parse', 'HEAD')


def test_removing_a_card_tree_does_not_touch_the_reference(repo, reference):
    from hermes_cli.worktree_ops import remove_worktree_atomically

    card = add(repo, 'card')
    assert remove_worktree_atomically(str(repo), card, force=True) is None
    assert not card.exists()
    assert clone._ready_commit(clone._prepare(repo, dict(os.environ))[0], reference) is not None


def test_submodule_repo_is_not_cloned(repo, tmp_path, monkeypatch):
    sub = tmp_path / 'sub'
    sub.mkdir()
    git(sub, 'init', '-q', '-b', 'main')
    git(sub, 'config', 'user.name', 'T')
    git(sub, 'config', 'user.email', 't@e.org')
    (sub / 'f').write_text('f')
    commit(sub, 'f')
    subprocess.run(['git', '-C', str(repo), '-c', 'protocol.file.allow=always', 'submodule', 'add', '-q',
                    str(sub), 'vendor'], check=True, capture_output=True)
    commit(repo, 'submodule')
    add(repo, 'first')
    used = clone_used(monkeypatch)
    card = add(repo, 'second')
    assert not used
    assert git(card, 'rev-parse', 'HEAD') == git(repo, 'rev-parse', 'HEAD')


def test_clone_that_ran_out_of_time_still_cleans_up_and_falls_back(repo, reference, tmp_path, monkeypatch):
    advance(repo)

    def spend_the_deadline(git_, src, dst):
        git_.deadline = clone.time.monotonic() - 1  # every further git call of the clone would raise
        raise clone.CloneFailed('clone deadline exceeded')

    monkeypatch.setattr(clone, '_populate', spend_the_deadline)
    card = add(repo, 'card')  # the leftover branch used to make this fail
    assert snapshot(card) == oracle(repo, tmp_path)
    assert git(card, 'branch', '--show-current') == 'card'
    assert staging_left(reference) == []


def test_killed_builder_does_not_block_the_retry(repo, reference, tmp_path):
    import sys

    advance(repo)
    script = (
        'import os, signal, sys\n'
        'from pathlib import Path\n'
        'from hermes_cli import kanban_worktree_clone as c\n'
        'c._populate = lambda *a: os.kill(os.getpid(), signal.SIGKILL)\n'
        'c.clone_from_reference(Path(sys.argv[1]), Path(sys.argv[1]) / ".worktrees" / "card", "card", False, "HEAD", dict(os.environ))\n'
    )
    root = Path(clone.__file__).resolve().parent.parent
    env = {**os.environ, 'PYTHONPATH': str(root), 'GIT_CONFIG_GLOBAL': os.devnull}
    done = subprocess.run([sys.executable, '-c', script, str(repo)], env=env, capture_output=True, timeout=120,
                          check=False)
    assert done.returncode < 0, done.stderr  # it really was killed mid-copy
    assert len([n for n in staging_left(reference) if not n.endswith('.lock')]) == 1
    assert 'staging/card.' in git(repo, 'worktree', 'list', '--porcelain')  # registered, holds the branch
    card = add(repo, 'card')  # clone and normal checkout would both fail on the held branch
    assert snapshot(card) == oracle(repo, tmp_path)
    assert staging_left(reference) == []


def test_live_builders_staging_is_not_reaped(repo, reference):
    with clone._staging_slot(reference, 'card.live0000') as staging:
        git(repo, 'worktree', 'add', '-q', '--no-checkout', '--detach', str(staging))
        clone._reap_dead_staging(repo, reference, clone._prepare(repo, dict(os.environ))[0])
        assert staging.is_dir()
    clone._reap_dead_staging(repo, reference, clone._prepare(repo, dict(os.environ))[0])
    assert not staging.exists()
    assert staging_left(reference) == []


def test_janitor_opt_out_marker_keeps_the_reference_usable(repo, reference, monkeypatch):
    tree = reference / 'tree'
    marker = tree / clone.KEEP_FULL_MARKER
    assert marker.exists()  # the disk janitor skips a tree holding this file
    assert clone._ready_commit(clone._prepare(repo, dict(os.environ))[0], reference) is not None
    (tree / '.env').write_text('secret')  # any other untracked file still disqualifies it
    assert clone._ready_commit(clone._prepare(repo, dict(os.environ))[0], reference) is None
    (tree / '.env').unlink()
    monkeypatch.setattr(clone, 'MAX_CHANGED_FILES', 1)
    advance(repo, extra=3)
    card = add(repo, 'card')  # a refresh runs `clean -x`, which must not leave the marker missing
    assert marker.exists()
    assert not (card / clone.KEEP_FULL_MARKER).exists()  # only tracked files arrive


def test_existing_target_path_skips_the_copy(repo, reference, monkeypatch):
    used = clone_used(monkeypatch)
    (repo / '.worktrees' / 'card').mkdir(parents=True)
    with pytest.raises(FileExistsError):
        add(repo, 'card')
    assert not used
    assert staging_left(reference) == []
