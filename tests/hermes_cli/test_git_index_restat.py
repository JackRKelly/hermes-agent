"""A cloned worktree gets its own stat data in the index instead of ``git reset --mixed`` hashing it.

Covers ``hermes_cli.git_index_restat`` and its use in ``kanban_worktree_clone._populate``:
every index entry equals the file's ``lstat``, the result equals a normal checkout, edits still
show, and each index form the module refuses falls back to ``reset --mixed`` with the same tree.
"""
import hashlib
import os
import struct
from pathlib import Path

import pytest

from hermes_cli import git_index_restat as restat_mod
from hermes_cli import kanban_worktree_clone as clone
from tests.hermes_cli import test_kanban_worktree_clone as base
from tests.hermes_cli.test_kanban_worktree_clone import add, advance, commit, git, oracle, refdir_of, snapshot

repo = base.repo  # the shared fixture, bound by name so pytest finds it here

pytestmark = pytest.mark.platforms("macos")


def record_git_calls(monkeypatch):
    """Every ``git`` argument list the clone path runs, in order."""
    calls, original = [], clone._Git.__call__

    def spy(self, cwd, *args, **kw):
        calls.append(args)
        return original(self, cwd, *args, **kw)

    monkeypatch.setattr(clone._Git, '__call__', spy)
    return calls


def record_clone_sources(monkeypatch):
    sources, original = [], clone._clone_file

    def spy(src, dst):
        sources.append(Path(src))
        return original(src, dst)

    monkeypatch.setattr(clone, '_clone_file', spy)
    return sources


def ran_mixed(calls):
    return ('reset', '-q', '--mixed') in calls


@pytest.fixture
def rich(repo):
    """The base repo plus the awkward files, then a seeded reference holding all of them."""
    (repo / 'empty').write_bytes(b'')
    (repo / 'with space.txt').write_text('s\n')
    (repo / 'ünï côdé.txt').write_text('u\n')
    (repo / 'dangling').symlink_to('does/not/exist')
    (repo / 'deep' / 'er').mkdir(parents=True)
    (repo / 'deep' / 'er' / 'f.txt').write_text('f\n')
    commit(repo, 'rich')
    add(repo, 'seed')  # the first add is a normal checkout and seeds the reference
    return refdir_of(repo)


def index_stats(tree):
    """path -> stat fields stored in *tree*'s index, from ``git ls-files --debug``."""
    out, name = {}, None
    for line in git(tree, '-c', 'core.quotePath=false', 'ls-files', '--debug').splitlines():
        if not line.startswith(' '):
            name = line
            out[name] = {}
            continue
        for part in line.split('\t'):
            key, _, value = part.strip().partition(': ')
            out[name][key] = value
    return out


def assert_index_equals_lstat(tree):
    stats = index_stats(tree)
    assert len(stats) > 5
    for name, got in stats.items():
        st = os.lstat(tree / name)
        c_s, c_ns = divmod(st.st_ctime_ns, 10**9)
        m_s, m_ns = divmod(st.st_mtime_ns, 10**9)
        assert got['ctime'] == f'{c_s}:{c_ns}', name
        assert got['mtime'] == f'{m_s}:{m_ns}', name
        assert (got['dev'], got['ino']) == (str(st.st_dev), str(st.st_ino)), name
        assert (got['uid'], got['gid'], got['size']) == (str(st.st_uid), str(st.st_gid), str(st.st_size)), name


def test_index_holds_the_clones_own_stat_data_and_nothing_was_hashed(repo, rich, monkeypatch):
    advance(repo)
    calls, sources = record_git_calls(monkeypatch), record_clone_sources(monkeypatch)
    written = []
    original = restat_mod.restat_file

    def check_written_index(src_index, dst_index, tree):
        original(src_index, dst_index, tree)
        # Right after the writer and before ``reset --hard`` can refresh anything: what the
        # writer produced must already equal the clone's lstat (a plain index copy would not).
        assert_index_equals_lstat(tree)
        written.append(tree)

    monkeypatch.setattr(restat_mod, 'restat_file', check_written_index)
    card = add(repo, 'card')
    assert calls, 'the clone path did not run'
    assert written, 'the index writer did not run'
    assert not ran_mixed(calls)
    assert_index_equals_lstat(card)
    # whole top-level entries, not one clone per file
    assert sources and all(p.parent == rich / 'tree' for p in sources)
    assert {p.name for p in sources} >= {'src', 'deep', 'link'}
    assert git(card, 'status', '--porcelain', '--ignored') == ''


def test_result_equals_a_normal_checkout(repo, rich, tmp_path):
    advance(repo)  # a file deleted, mode flips, an edit, files and a symlink added since the reference
    card = add(repo, 'card')
    expected = oracle(repo, tmp_path)
    assert snapshot(card) == expected
    assert ('link', 'does/not/exist') == expected['dangling']
    assert expected['empty'] == ('file', 0o644, b'')
    assert (card / 'ünï côdé.txt').read_text() == 'u\n' and (card / 'with space.txt').exists()
    assert os.access(card / 'plain.sh', os.X_OK) and not os.access(card / 'run.sh', os.X_OK)
    assert git(card, 'status', '--porcelain', '--ignored') == ''
    assert git(card, 'diff-index', '--quiet', 'HEAD') == ''


def test_edits_right_after_the_clone_show_in_status(repo, rich):
    card = add(repo, 'card')
    (card / 'src' / 'a.txt').write_text('b\n')  # same size as 'a\n'
    (card / 'empty').write_text('now not empty')
    os.chmod(card / 'run.sh', 0o644)
    (card / 'deep' / 'er' / 'f.txt').unlink()
    status = git(card, 'status', '--porcelain')
    assert [line.strip() for line in status.splitlines()] == ['D deep/er/f.txt', 'M empty', 'M run.sh', 'M src/a.txt']


def test_later_hard_reset_rewrites_only_what_differs(repo, rich):
    add(repo, 'card')
    advance(repo)
    card2 = add(repo, 'card2')
    before = {n: os.lstat(card2 / n).st_ino for n in ('deep/er/f.txt', 'with space.txt')}
    git(card2, 'reset', '-q', '--hard', 'HEAD~1')
    assert {n: os.lstat(card2 / n).st_ino for n in before} == before  # untouched: the index was trusted
    assert (card2 / 'src' / 'gone.txt').exists()


def split_index(tree):
    git(tree, 'update-index', '--split-index')


def skip_hash(tree):
    # Set in the repository, not with ``-c``: ``git status`` rewrites an index that is as new as its
    # files, and without the setting it puts the checksum back.
    git(tree, 'config', 'index.skipHash', 'true')
    git(tree, 'update-index', '--force-write-index')


REFUSED = {
    'version-4': lambda tree: git(tree, 'update-index', '--index-version', '4'),
    'skip-hash': skip_hash,
    'split-index': split_index,
}


@pytest.mark.parametrize('form', REFUSED)
def test_unsupported_index_goes_through_reset_mixed(repo, rich, tmp_path, monkeypatch, form):
    REFUSED[form](rich / 'tree')
    assert git(rich / 'tree', 'status', '--porcelain') == '?? ' + clone.KEEP_FULL_MARKER  # still clean
    advance(repo)
    calls = record_git_calls(monkeypatch)
    used = []
    original = clone._materialize
    monkeypatch.setattr(clone, '_materialize', lambda *a, **k: used.append(1) or original(*a, **k))
    card = add(repo, 'card')
    assert used, 'the clone path did not run'
    assert ran_mixed(calls)
    assert snapshot(card) == oracle(repo, tmp_path)
    assert git(card, 'status', '--porcelain', '--ignored') == ''


def test_truncated_index_goes_through_reset_mixed(repo, rich, tmp_path, monkeypatch):
    original = restat_mod.restat
    monkeypatch.setattr(restat_mod, 'restat', lambda data, tree: original(data[:-30], tree))
    calls = record_git_calls(monkeypatch)
    card = add(repo, 'card')
    assert ran_mixed(calls)
    assert snapshot(card) == oracle(repo, tmp_path)
    assert git(card, 'status', '--porcelain', '--ignored') == ''


def test_bad_checksum_and_every_cut_are_refusals_not_crashes(repo, rich, tmp_path):
    data = (Path(git(rich / 'tree', 'rev-parse', '--path-format=absolute', '--git-path', 'index'))).read_bytes()
    tree = rich / 'tree'
    assert restat_mod.restat(data, tree)  # the intact index is accepted
    for cut in (0, 5, 12, 40, len(data) // 2, len(data) - 21, len(data) - 1):
        with pytest.raises(restat_mod.IndexUnsupported):
            restat_mod.restat(data[:cut], tree)
    flipped = bytearray(data)
    flipped[20] ^= 0xFF
    with pytest.raises(restat_mod.IndexUnsupported, match='checksum'):
        restat_mod.restat(bytes(flipped), tree)
    zero = data[:-20] + bytes(20)
    with pytest.raises(restat_mod.IndexUnsupported, match='checksum'):
        restat_mod.restat(zero, tree)
    with pytest.raises(restat_mod.IndexUnsupported):  # a file the index names is missing from the tree
        restat_mod.restat(data, tmp_path)


def reseal(body):
    return body + hashlib.sha1(body).digest()


def test_entry_flags_and_extensions_are_refused_with_a_valid_checksum(repo, rich):
    tree = rich / 'tree'
    data = Path(git(tree, 'rev-parse', '--path-format=absolute', '--git-path', 'index')).read_bytes()
    body = bytearray(data[:-20])
    first_flags = 12 + 60
    for bit in (0x8000, 0x4000, 0x1000):  # assume-valid, extended, merge stage
        mutated = bytearray(body)
        flags = struct.unpack_from('>H', mutated, first_flags)[0]
        struct.pack_into('>H', mutated, first_flags, flags | bit)
        with pytest.raises(restat_mod.IndexUnsupported, match='plain'):
            restat_mod.restat(reseal(bytes(mutated)), tree)
    for name in (b'link', b'sdir'):
        ext = struct.pack('>4sI', name, 0)
        with pytest.raises(restat_mod.IndexUnsupported, match='extension'):
            restat_mod.restat(reseal(bytes(body) + ext), tree)
    # an optional (uppercase) extension other than TREE is dropped, not refused
    out = restat_mod.restat(reseal(bytes(body) + struct.pack('>4sI', b'UNTR', 1) + b'x'), tree)
    assert b'UNTR' not in out
