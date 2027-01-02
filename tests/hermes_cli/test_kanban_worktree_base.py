"""``kanban.worktree_base_refs``: a new card branch starts from the configured ref, not the root's HEAD."""
import logging
import os
import subprocess
from pathlib import Path

import psutil
import pytest

from hermes_cli import kanban_db_workspace as ws


def git(repo, *args, check=True):
    return subprocess.run(['git', '-C', str(repo), *args], check=check, capture_output=True,
                          text=True, timeout=60).stdout.strip()


def commit(repo, name):
    (repo / name).write_text(name)
    git(repo, 'add', '-A')
    git(repo, 'commit', '-q', '-m', name)
    return git(repo, 'rev-parse', 'HEAD')


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repo whose ``HEAD`` (branch main) is one commit behind ``origin/dev``."""
    monkeypatch.setattr(psutil, 'process_iter', lambda *args: psutil.Process().children())
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', os.devnull)
    root = tmp_path.resolve() / 'repo'
    root.mkdir()
    git(root, 'init', '-q', '-b', 'main')
    git(root, 'config', 'user.name', 'Test')
    git(root, 'config', 'user.email', 'test@example.org')
    (root / '.gitignore').write_text('.worktrees/\n')
    old = commit(root, 'old')
    new = commit(root, 'new')
    # A remote-tracking ref, as `git fetch` leaves it; the root's HEAD stays on `old`.
    git(root, 'update-ref', 'refs/remotes/origin/dev', new)
    git(root, 'reset', '-q', '--hard', old)
    return root, old, new


def configure(monkeypatch, value):
    """Put ``kanban.worktree_base_refs`` in the config file the dispatcher reads."""
    import yaml

    home = Path(os.environ['HERMES_HOME'])
    (home / 'config.yaml').write_text(yaml.safe_dump({'kanban': {'worktree_base_refs': value}}))


def add(root, name='card'):
    target = root / '.worktrees' / name
    ws._add_worktree(root, target, name)
    return target


def head(tree):
    return git(tree, 'rev-parse', 'HEAD')


def test_configured_base_is_used_not_the_roots_head(repo, monkeypatch):
    root, old, new = repo
    configure(monkeypatch, {str(root): 'origin/dev'})
    tree = add(root)
    assert head(tree) == new != old


def test_new_branch_has_no_upstream(repo, monkeypatch):
    root, _, _ = repo
    configure(monkeypatch, {str(root): 'origin/dev'})
    tree = add(root)
    assert git(tree, 'config', '--get', 'branch.card.merge', check=False) == ''
    assert git(tree, 'rev-parse', '--abbrev-ref', 'card@{upstream}', check=False) == ''


def test_existing_branch_is_untouched(repo, monkeypatch):
    root, old, new = repo
    git(root, 'branch', 'card', old)
    configure(monkeypatch, {str(root): 'origin/dev'})
    assert head(add(root)) == old


def test_repository_not_in_the_map_uses_head(repo, monkeypatch, tmp_path):
    root, old, _ = repo
    configure(monkeypatch, {str(tmp_path / 'elsewhere'): 'origin/dev'})
    assert head(add(root)) == old


def test_default_empty_map_uses_head(repo, monkeypatch):
    root, old, _ = repo
    configure(monkeypatch, {})
    assert head(add(root)) == old


def test_tilde_path_matches(repo, monkeypatch, tmp_path):
    root, _, new = repo
    monkeypatch.setenv('HOME', str(tmp_path))
    configure(monkeypatch, {'~/repo': 'origin/dev'})
    assert head(add(root)) == new


def test_symlinked_path_matches(repo, monkeypatch, tmp_path):
    root, _, new = repo
    link = tmp_path / 'link'
    link.symlink_to(root)
    configure(monkeypatch, {str(link): 'origin/dev'})
    assert head(add(root)) == new


def test_missing_ref_warns_and_uses_head(repo, monkeypatch, caplog):
    root, old, _ = repo
    configure(monkeypatch, {str(root): 'origin/nope'})
    with caplog.at_level(logging.WARNING):
        tree = add(root)
    assert head(tree) == old
    warned = [r.getMessage() for r in caplog.records if 'worktree_base_refs' in r.getMessage()]
    assert len(warned) == 1 and str(root) in warned[0] and 'origin/nope' in warned[0]


@pytest.mark.parametrize('bad', ['origin/dev', ['origin/dev'], 7])
def test_malformed_setting_warns_and_uses_head(repo, monkeypatch, caplog, bad):
    root, old, _ = repo
    configure(monkeypatch, bad)
    with caplog.at_level(logging.WARNING):
        tree = add(root)
    assert head(tree) == old
    assert sum('worktree_base_refs' in r.getMessage() for r in caplog.records) == 1


def test_malformed_entry_warns_and_uses_head(repo, monkeypatch, caplog):
    root, old, _ = repo
    configure(monkeypatch, {str(root): ['origin/dev']})
    with caplog.at_level(logging.WARNING):
        assert head(add(root)) == old
    assert sum('worktree_base_refs' in r.getMessage() for r in caplog.records) == 1


@pytest.mark.platforms('macos')
def test_clone_path_uses_the_configured_base(repo, monkeypatch):
    """Seed the reference on the old commit, then a card must come out on origin/dev via the clone."""
    root, old, new = repo
    add(root, 'seed')  # no setting yet: a normal checkout of HEAD seeds the reference
    used = []
    original = ws.run_copy

    def observe(*args):
        result = original(*args)
        if result:
            used.append(args[2])
        return result

    monkeypatch.setattr(ws, 'run_copy', observe)
    configure(monkeypatch, {str(root): 'origin/dev'})
    tree = add(root)
    assert used == [new]  # built by the clone path, from the configured sha
    assert head(tree) == new
    assert git(tree, 'config', '--get', 'branch.card.merge', check=False) == ''
    assert git(tree, 'status', '--porcelain') == ''


@pytest.mark.platforms('macos')
def test_clone_path_existing_branch_is_untouched(repo, monkeypatch):
    root, old, _ = repo
    add(root, 'seed')
    git(root, 'branch', 'card', old)
    configure(monkeypatch, {str(root): 'origin/dev'})
    assert head(add(root)) == old
