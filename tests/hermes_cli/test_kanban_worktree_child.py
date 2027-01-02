"""Real Git and isolated clone/seed workers, including death with a registered staging tree."""
import logging

import psutil
import pytest

from hermes_cli import kanban_db_workspace as ws
from hermes_cli import kanban_worktree_child as child
from hermes_cli import kanban_worktree_clone as clone
from hermes_cli import process_identity
from tests.hermes_cli import test_kanban_worktree_clone as base
from tests.hermes_cli.test_kanban_worktree_clone import add, advance, commit, git, refdir_of, staging_left

pytestmark = pytest.mark.platforms('posix')
repo = base.repo

# Only substitute the filesystem primitive on hosts without clonefile. Run the same
# isolated entry point, Git, index, staging and process supervision on both hosts.
_BOOT = '''
import os, sys, shutil, subprocess, signal
from pathlib import Path
assert sys.flags.isolated and sys.flags.no_site
sys.path.insert(0, str(Path(sys.argv[1]).resolve().parent.parent))
del sys.argv[0]
from hermes_cli import kanban_worktree_child as child
c = child.clone
if c._clonefile() is None:
    def copy(src, dst):
        if os.path.isdir(src) and not os.path.islink(src):
            shutil.copytree(src, dst, symlinks=True)
        else:
            shutil.copy2(src, dst, follow_symlinks=False)
    c._clone_file = copy
'''


@pytest.fixture
def worker(repo, monkeypatch):
    monkeypatch.setattr(ws, 'run_copy', child.run_copy)
    portable = clone._clonefile() is None
    if portable:
        monkeypatch.setattr(clone, '_clonefile', lambda: object())
    spawn = process_identity.spawn_owned
    faults = []

    def launch(argv, **kwargs):
        if kwargs['purpose'] == 'worktree copy' and (portable or faults):
            fault = faults.pop() if faults else ''
            if fault == 'start':
                raise OSError('cannot start worker')
            argv = [*argv[:3], '-c', _BOOT + fault + '\nchild._main()', *argv[3:]]
        return spawn(argv, **kwargs)

    monkeypatch.setattr(process_identity, 'spawn_owned', launch)
    return faults


def test_isolated_clone_and_seed(repo, worker, monkeypatch, caplog):
    def forbidden(*args, **kwargs):
        pytest.fail('gateway touched the index or scanned files')

    monkeypatch.setattr(clone.git_restat, 'restat_file', forbidden)
    monkeypatch.setattr(clone, '_pristine', forbidden)
    monkeypatch.setattr(clone, '_populate', forbidden)
    with caplog.at_level(logging.INFO, logger=clone.__name__):
        add(repo, 'seed')
    assert any(r.levelno == logging.INFO and r.message.startswith('worktree reference seeded at ')
               for r in caplog.records)
    advance(repo)
    guard_normal_add(monkeypatch)
    assert git(add(repo, 'card'), 'rev-parse', 'HEAD') == git(repo, 'rev-parse', 'HEAD')


def guard_normal_add(monkeypatch):
    spawn = process_identity.spawn_owned

    def only_copy(argv, **kwargs):
        if kwargs['purpose'] == 'git worktree add':
            pytest.fail('unexpected normal checkout')
        return spawn(argv, **kwargs)

    monkeypatch.setattr(process_identity, 'spawn_owned', only_copy)


@pytest.mark.parametrize('failure', ['start', 'crash', 'exit', 'timeout'])
@pytest.mark.parametrize('existing', [False, True])
def test_worker_failure(repo, worker, monkeypatch, failure, existing, caplog):
    add(repo, 'seed')
    ref = refdir_of(repo)
    if existing:
        git(repo, 'branch', 'card')
    advance(repo)
    expected = git(repo, 'rev-parse', 'card' if existing else 'HEAD')
    if failure == 'timeout':
        monkeypatch.setattr(clone, 'CLONE_DEADLINE_SECONDS', 3)
        monkeypatch.setattr(clone, 'CLEANUP_SECONDS', 1)
    action = {
        'crash': 'os.kill(os.getpid(), signal.SIGKILL)',
        'exit': 'os._exit(17)',
        'timeout': 'signal.pause()',
    }
    if failure == 'start':
        worker.append('start')
    else:
        worker.append(f'''
def interrupt(git, src, dst):
    assert (dst / '.git').exists()
    pid = os.getpid()
    if {failure!r} == 'timeout':
        pid = subprocess.Popen(['git', '-c', 'alias.hang=!exec sleep 60', 'hang']).pid
    (src.parent / 'interrupted').write_text(str(pid))
    {action[failure]}
c._populate = interrupt
''')
    card = add(repo, 'card')
    assert not worker
    assert any(r.levelno == logging.WARNING and 'using a normal checkout' in r.message for r in caplog.records)
    if failure != 'start':
        pid = int((ref / 'interrupted').read_text())
        assert not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    assert git(card, 'rev-parse', 'HEAD') == expected == git(repo, 'rev-parse', 'card')
    assert git(card, 'branch', '--show-current') == 'card'
    assert git(card, 'status', '--porcelain') == ''
    assert not staging_left(ref)
    assert '/staging/' not in git(repo, 'worktree', 'list', '--porcelain')


def test_one_large_commit_refreshes_to_base_not_card(repo, worker, monkeypatch):
    add(repo, 'seed')
    for n in range(1001):
        (repo / f'file{n}').touch()
    commit(repo, 'large change')
    tip = git(repo, 'rev-parse', 'HEAD')
    git(repo, 'switch', '-qc', 'card')
    (repo / 'private').touch()
    commit(repo, 'card only')
    git(repo, 'switch', '-q', 'main')
    git(repo, 'reset', '--hard', 'HEAD~1')
    monkeypatch.setattr(ws, '_start_point', lambda root: tip)
    guard_normal_add(monkeypatch)
    assert (add(repo, 'card') / 'private').exists()
    assert clone._read_marker(refdir_of(repo)) == tip


def test_many_commits_one_path_keeps_reference(repo, worker, monkeypatch):
    add(repo, 'seed')
    old = git(repo, 'rev-parse', 'HEAD')
    (repo / 'one').touch()
    commit(repo, 'one path')
    tree = git(repo, 'rev-parse', 'HEAD^{tree}')
    parent = 'HEAD'
    for _ in range(201):
        parent = git(repo, 'commit-tree', tree, '-p', parent, '-m', 'empty')
    git(repo, 'branch', 'card', parent)
    guard_normal_add(monkeypatch)
    assert git(add(repo, 'card'), 'rev-parse', 'HEAD') == parent
    assert clone._read_marker(refdir_of(repo)) == old


def test_old_branch_skips_scans_and_never_moves_reference(repo, worker, monkeypatch):
    git(repo, 'branch', 'old')
    advance(repo)
    add(repo, 'seed')
    marker = clone._read_marker(refdir_of(repo))
    assert marker == git(repo, 'rev-parse', 'HEAD')
    # Run both operations inline so an expensive scan trips the parent spy.
    monkeypatch.setattr(ws, 'run_copy', base.inline_copy)
    monkeypatch.setattr(clone, 'MAX_CHANGED_FILES', 1)
    monkeypatch.setattr(clone, '_ready_commit', lambda *a: pytest.fail('scanned reference'))
    assert (add(repo, 'old') / 'src/gone.txt').exists()
    assert clone._read_marker(refdir_of(repo)) == marker
