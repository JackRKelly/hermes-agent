"""Launcher retries must not inherit an interrupted checkout."""
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import psutil
import pytest

from hermes_cli import kanban_db_workspace as ws


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True,
                          text=True, timeout=15).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    # Limit cwd probes to our test processes, never the real gateway's home.
    monkeypatch.setattr(psutil, 'process_iter', lambda *args: psutil.Process().children())
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', os.devnull)
    root = tmp_path.resolve()
    git(root, 'init', '-b', 'main')
    git(root, 'config', 'user.name', 'Test')
    git(root, 'config', 'user.email', 'test@example.org')
    (root / 'tracked').write_text('original')
    (root / 'missing').write_text('restore me')
    git(root, 'add', '.')
    git(root, 'commit', '-m', 'base')
    return root


@pytest.fixture(params=['requested', 'ensure'])
def reuse(request, repo):
    target = repo / '.worktrees' / 'card'
    task = SimpleNamespace(workspace_path=str(target), id='card', branch_name='topic')

    def launch():
        if request.param == 'requested':
            assert ws._resolve_worktree_workspace(task) == (target, 'topic')
        else:
            ws._ensure_git_worktree(repo, target, 'topic')

    return target, launch


def checkout(repo, target, lock='initializing'):
    git(repo, 'worktree', 'add', '-b', 'topic', str(target))
    if lock:
        git(repo, 'worktree', 'lock', '--reason', lock, str(target))
    return Path(git(target, 'rev-parse', '--absolute-git-dir'))


def test_bare_directory_preserved(repo, reuse):
    target, launch = reuse
    git(repo, 'branch', 'topic')
    tip = git(repo, 'rev-parse', 'topic')
    target.mkdir(parents=True)
    (target / 'mine').write_text('keep')
    with pytest.raises(RuntimeError, match='card'):
        launch()
    assert (target / 'mine').read_text() == 'keep'
    assert git(repo, 'rev-parse', 'topic') == tip
    assert not (target / '.git').exists()


@pytest.mark.parametrize('lock', ['', 'initializing'])
def test_rebuild(repo, reuse, lock):
    target, launch = reuse
    admin = checkout(repo, target, lock)
    git(target, 'commit', '--allow-empty', '-m', 'branch work')
    tip = git(target, 'rev-parse', 'HEAD')
    (admin / 'index').unlink()
    (admin / 'index.lock').touch()
    (target / 'missing').unlink()
    launch()
    assert (target / 'missing').read_text() == 'restore me'
    assert git(target, 'status', '--porcelain') == ''
    assert git(target, 'branch', '--show-current') == 'topic'
    assert git(target, 'rev-parse', 'HEAD') == tip
    assert 'locked' not in git(repo, 'worktree', 'list', '--porcelain')


@pytest.mark.parametrize('case', ['edited', 'untracked', 'ignored', 'detached', 'dirty-index', 'bad-index'])
def test_preserves_work(repo, reuse, case):
    target, launch = reuse
    admin = checkout(repo, target)
    if case == 'detached':
        git(target, 'switch', '--detach')
        git(target, 'commit', '--allow-empty', '-m', 'only here')
    elif case in ('untracked', 'ignored'):
        if case == 'ignored':
            (repo / '.git/info/exclude').write_text('mine\n')
        (target / 'mine').write_text('keep')
    elif case == 'bad-index':
        (admin / 'index').write_bytes(b'broken')
    else:
        (target / 'tracked').write_text('changed')
    if not case.endswith('index'):
        (admin / 'index').unlink()

    def snapshot():
        return {p: p.read_bytes() for root in (admin, target) for p in root.rglob('*') if p.is_file()}

    before = snapshot()
    reason = {'edited': 'differs', 'untracked': 'untracked', 'ignored': 'untracked',
              'detached': 'detached', 'dirty-index': 'dirty', 'bad-index': 'index'}[case]
    with pytest.raises(RuntimeError, match=f'card: .*{reason}'):
        launch()
    assert snapshot() == before


@pytest.mark.parametrize('lock', ['', 'user', 'initializing'])
def test_reuse_in_place(repo, reuse, lock):
    target, launch = reuse
    admin = checkout(repo, target, lock)
    if lock != 'initializing':
        (target / 'tracked').write_text('changed')
    before = (target / 'tracked').stat().st_ino
    launch()
    assert (target / 'tracked').stat().st_ino == before
    assert (admin / 'locked').exists() == (lock == 'user')
    if lock != 'initializing':
        assert (target / 'tracked').read_text() == 'changed'


def test_live_checkout(repo, reuse):
    target, launch = reuse
    admin = checkout(repo, target)
    with subprocess.Popen([sys.executable, '-c', 'input()'], cwd=target, stdin=subprocess.PIPE) as child:
        try:
            with pytest.raises(RuntimeError, match='in use'):
                launch()
            assert (admin / 'locked').exists()
        finally:
            child.terminate()


@pytest.mark.platforms('posix')
@pytest.mark.parametrize('failure', ['timeout-new', 'timeout-existing', 'nonzero', 'cleanup-error', 'exception'])
def test_failed_add(repo, monkeypatch, failure):
    target = repo / 'card'
    if failure == 'timeout-existing':
        git(repo, 'branch', 'topic')
    shim = repo / 'git'
    shim.write_text('''#!/bin/sh
set -eu
case " $* " in
  *" worktree add "*)
    printf '%s\\n' "$LC_ALL" "$*" > flags
    "$REAL_GIT" "$@"
    "$REAL_GIT" worktree lock --reason initializing card
    rm "$("$REAL_GIT" -C card rev-parse --absolute-git-dir)/index" card/missing
    sleep 20 </dev/null >/dev/null 2>&1 &
    echo $! > child
    case "$FAIL" in timeout*) wait ;; *) echo failed-add >&2; exit 42 ;; esac ;;
  *) exec "$REAL_GIT" "$@" ;;
esac
''')
    shim.chmod(0o755)
    monkeypatch.chdir(repo)
    from hermes_cli import process_identity
    spawn = process_identity.spawn_owned

    def fake_git(argv, **kwargs):
        kwargs['env'].update(REAL_GIT=argv[0], FAIL=failure)
        proc = spawn([str(shim), *argv[1:]], **kwargs)
        if failure == 'exception':
            communicate = proc.communicate

            def interrupted(*args, **options):
                communicate(*args, **options)
                raise OSError('interrupted')

            monkeypatch.setattr(proc, 'communicate', interrupted)
        return proc

    monkeypatch.setattr(process_identity, 'spawn_owned', fake_git)
    monkeypatch.setenv('LC_ALL', 'C.UTF-8')
    assert ws.WORKTREE_ADD_TIMEOUT == 300
    monkeypatch.setattr(ws, 'WORKTREE_ADD_TIMEOUT', 3)
    if failure == 'cleanup-error':
        monkeypatch.setattr(ws, 'remove_worktree_atomically', lambda *a, **kw: 'cannot prune')
    expected = subprocess.TimeoutExpired if failure.startswith('timeout') else RuntimeError
    if failure == 'exception':
        expected = OSError
    with pytest.raises(expected) as exc:
        ws._ensure_git_worktree(repo, target, 'topic')
    child = int((repo / 'child').read_text())
    assert not psutil.pid_exists(child)
    flags = (repo / 'flags').read_text()
    assert flags.startswith('C\n')
    assert '-c checkout.workers=8 -c checkout.thresholdForParallelism=100' in flags
    if expected is RuntimeError:
        assert 'failed-add' in str(exc.value)
    if failure == 'cleanup-error':
        assert 'cannot prune' in str(exc.value)
        return
    assert not target.exists()
    assert str(target) not in git(repo, 'worktree', 'list', '--porcelain')
    assert git(repo, 'rev-parse', 'topic') == git(repo, 'rev-parse', 'HEAD')
    monkeypatch.setattr(process_identity, 'spawn_owned', spawn)
    ws._ensure_git_worktree(repo, target, 'topic')
    assert git(target, 'branch', '--show-current') == 'topic'
    assert git(target, 'status', '--porcelain') == ''


def test_sibling_fallback_ignores_unfinished_tree(repo):
    # A decompose child pointed at another task's broken tree uses its own worktree.
    parent = repo / '.worktrees' / 'parent'
    admin = checkout(repo, parent)
    (admin / 'index').unlink()
    (parent / 'tracked').write_text('parent edit')
    task = SimpleNamespace(workspace_path=str(parent), id='child', branch_name='child-branch')
    child = repo / '.worktrees' / 'child'
    assert ws._resolve_worktree_workspace(task) == (child, 'child-branch')
    assert git(child, 'branch', '--show-current') == 'child-branch'
    assert (parent / 'tracked').read_text() == 'parent edit'
    assert not (admin / 'index').exists()
