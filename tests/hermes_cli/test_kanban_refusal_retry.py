"""When a machine's refusal still bars a remote_only start, which folders may start, and which machine is chosen."""
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hermes_cli import kanban_db as kb, kanban_db_dispatch as dispatch, kanban_remote_commands as remote
from hermes_cli.kanban_cpu_guard import CpuTick
from tests.hermes_cli.test_kanban_cpu_guard import POLICY
from tests.hermes_cli.test_kanban_places import _prepare
from tests.hermes_cli.test_kanban_remote_commands import _sweep, latest
from tests.hermes_cli.test_kanban_urgent_lane import _card, _running, _tick

pytest_plugins = ['tests.hermes_cli.test_kanban_urgent_lane', 'tests.hermes_cli.test_kanban_places']


def _refuse(conn, task, *, marked, legacy=False):
    """One finished run that the helper refused, back in the queue; `marked` = it was remote_only."""
    receipt = {'machine': None, 'reason': 'busy'}
    if not legacy:
        receipt.update(remote.remote_places(conn).marker(task, 'builder'))
    run = kb.claim_task(conn, task).current_run_id
    with kb.write_txn(conn):
        if marked:
            kb._append_event(conn, task, 'remote_only', {'cause': 'cpu'}, run_id=run)
        kb._append_event(conn, task, 'remote_commands', receipt, run_id=run)
        conn.execute("UPDATE tasks SET status='ready', claim_lock=NULL WHERE id=?", (task,))


def _may_start(conn, task):
    places = remote.remote_places(conn)
    row = next(r for r in dispatch._dispatch_rows(conn, include_review=False) if r['id'] == task)
    return places.eligible(row)


@pytest.fixture
def helper(fleet, tmp_path):
    """The prepare helper is a real file so we can change its bytes or just metadata."""
    conn, cfg = fleet
    cfg['prepare'] = str(tmp_path / 'prepare')
    (tmp_path / 'prepare').write_text('#!/bin/sh\n')
    return conn, cfg


def test_remote_only_refusal_blocks_until_edit_or_new_helper(helper):
    conn, _ = helper
    task = _card(conn, 'refused', 'builder')
    assert _may_start(conn, task)
    _refuse(conn, task, marked=True)
    assert not _may_start(conn, task)
    with kb.write_txn(conn):
        kb._append_event(conn, task, 'edited', {'fields': ['body']})
    assert _may_start(conn, task)
    # The next refusal counts again, and an older edit does not lift it.
    _refuse(conn, task, marked=True)
    assert not _may_start(conn, task)
    # Even a newer filesystem change time is not evidence of a new helper.
    conn.execute("UPDATE task_events SET created_at=created_at-100 WHERE kind='remote_commands'")
    Path(helper[1]['prepare']).touch()
    assert not _may_start(conn, task)


@pytest.mark.parametrize('legacy', [False, True])
def test_cloned_helper_allows_one_retry_even_with_old_mtime(helper, spawn_fn, spawns, monkeypatch, legacy):
    conn, cfg = helper
    _running(conn, 16, 'busy')
    task = _card(conn, 'refused', 'builder')
    _refuse(conn, task, marked=True, legacy=legacy)
    if not legacy:
        Path(cfg['prepare']).write_text('changed')
    os.utime(cfg['prepare'], (1, 1))
    # Don't let a newer ctime grant the retry.
    conn.execute("UPDATE task_events SET created_at=created_at+100 WHERE kind='remote_commands'")
    _tick(conn, spawn_fn)
    assert spawns == [task]
    card = kb.get_task(conn, task)
    assert card is not None and card.current_run_id is not None
    run = card.current_run_id
    assert not _prepare(conn, task, monkeypatch, 3)
    _sweep(conn, dict(task_id=task, run_id=run), monkeypatch)
    card = kb.get_task(conn, task)
    assert card is not None and card.status == 'ready'
    _tick(conn, spawn_fn)
    _tick(conn, spawn_fn)
    assert spawns == [task]


def test_unreadable_helper_keeps_the_refusal(fleet):
    conn, _ = fleet  # prepare='helper' does not exist
    task = _card(conn, 'refused', 'builder')
    _refuse(conn, task, marked=True)
    conn.execute("UPDATE task_events SET created_at=created_at-100 WHERE kind='remote_commands'")
    assert not _may_start(conn, task)


def test_ordinary_refusal_gets_one_remote_only_try(helper):
    conn, _ = helper
    task = _card(conn, 'ordinary', 'builder')
    _refuse(conn, task, marked=False)
    assert _may_start(conn, task)
    _refuse(conn, task, marked=True)
    assert not _may_start(conn, task)


def _paths(conn, **paths):
    cards = {}
    for name, path in paths.items():
        cards[name] = _card(conn, name, 'builder')
        conn.execute('UPDATE tasks SET workspace_path=? WHERE id=?', (path, cards[name]))
    return cards


def test_workspaces_limit_remote_only_starts(helper, tmp_path, monkeypatch):
    conn, cfg = helper
    monkeypatch.setenv('HOME', str(tmp_path))
    cards = _paths(conn, inside=str(tmp_path / 'wt' / 'one'), home='~/wt/two', outside=str(tmp_path / 'other' / 'one'),
                   nested=str(tmp_path / 'wt' / 'a' / 'b'), none=None)
    assert all(_may_start(conn, t) for t in cards.values())  # unset: no check
    cfg['workspaces'] = []
    assert not any(_may_start(conn, t) for t in cards.values())
    cfg['workspaces'] = ['~/wt/']
    assert {name: _may_start(conn, t) for name, t in cards.items()} == dict(
        inside=True, home=True, outside=False, nested=False, none=False)


def test_pathless_review_uses_only_listed_scratch_root(helper, spawn_fn, spawns, tmp_path):
    conn, cfg = helper
    cfg['profiles'] = ['reviewer']
    _running(conn, 16, 'busy')
    for kind in ('worktree', 'dir'):
        task = _card(conn, kind, 'reviewer', status='review')
        conn.execute('UPDATE tasks SET workspace_kind=? WHERE id=?', (kind, task))
    scratch = _card(conn, 'scratch', 'reviewer', status='review')
    card = kb.get_task(conn, scratch)
    assert card and not card.workspace_path
    cfg['workspaces'] = [str(tmp_path / 'other')]
    _tick(conn, spawn_fn, cpu_tick=CpuTick(POLICY, 10))
    assert not spawns
    cfg['workspaces'] = [str(kb.workspaces_root())]
    _tick(conn, spawn_fn, cpu_tick=CpuTick(POLICY, 10))
    assert spawns == [scratch] and kb._latest_event(conn, scratch, 'remote_only')
    card = kb.get_task(conn, scratch)
    assert card and card.workspace_path and Path(card.workspace_path).parent == kb.workspaces_root()
    assert not conn.execute("SELECT 1 FROM task_events WHERE kind='remote_only' AND task_id!=?", (scratch,)).fetchone()


def test_pathless_builder_gets_only_one_try(helper, spawn_fn, spawns, monkeypatch):
    conn, cfg = helper
    cfg['workspaces'] = [str(kb.workspaces_root())]
    _running(conn, 16, 'busy')
    task = _card(conn, 'scratch', 'builder')
    _tick(conn, spawn_fn)
    assert spawns == [task]
    card = kb.get_task(conn, task)
    assert card
    run = dict(task_id=task, run_id=card.current_run_id)
    assert not _prepare(conn, task, monkeypatch, 3)
    _sweep(conn, run, monkeypatch)
    _tick(conn, spawn_fn)
    _tick(conn, spawn_fn)
    assert spawns == [task]
    with kb.write_txn(conn):
        kb._append_event(conn, task, 'edited', {'fields': ['body']})
    _tick(conn, spawn_fn)
    assert spawns == [task, task]


def test_workspace_veto_keeps_the_try_and_writes_nothing(helper, tmp_path, spawn_fn, spawns):
    conn, cfg = helper
    cfg['workspaces'] = [str(tmp_path / 'wt')]
    _running(conn, 16, 'busy')
    cards = _paths(conn, outside=str(tmp_path / 'other' / 'x'), none=None)
    _tick(conn, spawn_fn)
    assert spawns == []
    assert not conn.execute("SELECT 1 FROM task_events WHERE kind IN ('remote_only','remote_commands') "
                            "AND task_id IN (?,?)", list(cards.values())).fetchone()
    inside = _paths(conn, inside=str(tmp_path / 'wt' / 'x'))['inside']
    _tick(conn, spawn_fn)
    assert spawns == [inside] and kb._latest_event(conn, inside, 'remote_only')


@pytest.mark.parametrize('bad', ['~/wt', 3, {'a': 1}, [1], ['']])
def test_wrong_workspaces_type_gives_no_places(helper, bad):
    conn, cfg = helper
    assert remote.remote_places(conn) is not None
    cfg['workspaces'] = bad
    assert remote.remote_places(conn) is None


def _machine(name, max_running, **extra):
    return dict(name=name, host='h', user='u', max_running=max_running, **extra)


@pytest.mark.parametrize('change', ['room', 'paused', 'edit', 'helper', 'refuse', 'race'])
def test_partial_refusal(helper, spawn_fn, spawns, monkeypatch, change):
    conn, cfg = helper
    _running(conn, 16, 'busy')
    limits = {'builder': 0}
    mac = _machine('mac', 2, max_running_by_profile=limits)
    cfg['machines'] = [_machine('pc', 1), mac, _machine('off', 1, enabled=False)]
    task = _card(conn, 'UI', 'builder')
    if change == 'paused':
        limits['builder'] = 1
        with kb.write_txn(conn):
            kb._append_event(conn, task, 'remote_commands', {'unavailable': ['mac']})
    _tick(conn, spawn_fn)
    assert spawns == [task]
    card = kb.get_task(conn, task)
    assert card is not None
    first = dict(task_id=task, run_id=card.current_run_id)
    assert not _prepare(conn, task, monkeypatch, 6)
    _sweep(conn, first, monkeypatch)
    _tick(conn, spawn_fn)
    assert spawns == [task]  # the PC is still free, but it already said no
    if change == 'edit':
        with kb.write_txn(conn):
            kb._append_event(conn, task, 'edited', {'fields': ['body']})
    elif change == 'helper':
        Path(cfg['prepare']).write_text('changed')
        conn.execute("UPDATE task_events SET created_at=created_at+100 WHERE kind='remote_commands'")
    else:
        limits['builder'] = 1
        conn.execute("UPDATE task_events SET created_at=created_at-601 WHERE kind='remote_commands' AND run_id IS NULL")
    expected = 'pc' if change in ('edit', 'helper') else 'mac'
    places = remote.remote_places(conn)
    places.charge(task, 'builder', True)
    assert places.used == {expected: 1}
    _tick(conn, spawn_fn)
    assert spawns == [task, task]
    assert latest(conn, first)['untried'] == ['mac']
    assert remote.remote_places(conn).used == {expected: 1}
    card = kb.get_task(conn, task)
    assert card is not None
    second = dict(task_id=task, run_id=card.current_run_id)
    if change == 'race':
        limits['builder'] = 0  # lost the place between dispatch and reservation
        assert not _prepare(conn, task, monkeypatch, 0)
        _sweep(conn, second, monkeypatch)
        assert not _may_start(conn, task)
        limits['builder'] = 1
        assert _may_start(conn, task)
    elif change == 'refuse':
        assert not _prepare(conn, task, monkeypatch, 6)
        _sweep(conn, second, monkeypatch)
        assert latest(conn, second)['skipped'] == {'mac': 'busy'}
        assert not latest(conn, second).get('untried')
        assert not _may_start(conn, task)
    else:
        assert _prepare(conn, task, monkeypatch, 0)
        assert latest(conn, second)['machine'] == expected


def test_free_picks_the_largest_share():
    pc, mac = _machine('pc', 1), _machine('mac', 8)
    for used in range(7):  # the new Mac is busy but not full: the empty PC still goes first
        assert remote._free([pc, mac], {'mac': used})[0] is pc
    assert remote._free([pc, mac], {'pc': 1, 'mac': 7})[0] is mac
    assert remote._free([pc, mac], {'pc': 1, 'mac': 8})[0] is None
    # 4 of 8 free beats 1 of 4 free; equal shares follow config order either way round.
    assert remote._free([_machine('a', 4), _machine('b', 8)], {'a': 3, 'b': 4})[0]['name'] == 'b'
    assert remote._free([pc, mac], {})[0] is pc and remote._free([mac, pc], {})[0] is mac
    assert remote._free([_machine('a', 2), _machine('b', 4)], {'a': 1, 'b': 2})[0]['name'] == 'a'


def test_full_disabled_and_zero_machines_are_never_picked():
    zero, off, full, ok = (_machine('zero', 0), _machine('off', 4, enabled=False), _machine('full', 1), _machine('ok', 3))
    assert remote._free([zero, off, full, ok], {'full': 1}) == (ok, 1)
    assert remote._free([zero, off, full], {'full': 1}) == (None, 0)


def test_query_count_does_not_grow_with_the_queue(helper, tmp_path):
    conn, cfg = helper
    cfg['workspaces'] = [str(tmp_path / 'wt')]

    def queries(n):
        ids = []
        for i in range(n):
            task = _card(conn, f'q{n}-{i}', 'builder')
            conn.execute('UPDATE tasks SET workspace_path=? WHERE id=?', (str(tmp_path / 'wt' / task), task))
            _refuse(conn, task, marked=i % 2 == 0)
            ids.append(task)
        seen = []
        conn.set_trace_callback(seen.append)
        places = remote.remote_places(conn)
        for row in dispatch._dispatch_rows(conn, include_review=False):
            places.waiting(row['id'], row['assignee'], True)
            places.eligible(row)
        conn.set_trace_callback(None)
        return len(seen)

    assert queries(200) == queries(5)


def test_work_in_another_profile_resets_refusal(helper):
    conn, _ = helper
    task = _card(conn, 'refused', 'builder')
    _refuse(conn, task, marked=True)
    conn.execute("UPDATE tasks SET assignee='reviewer' WHERE id=?", (task,))
    run = kb.claim_task(conn, task).current_run_id
    with kb.write_txn(conn):
        kb._append_event(conn, task, 'worker_bound', {'pid': 123}, run_id=run)
        conn.execute("UPDATE tasks SET status='ready', claim_lock=NULL, assignee='builder' WHERE id=?", (task,))
    assert _may_start(conn, task)
    _refuse(conn, task, marked=True)
    assert not _may_start(conn, task)


def _timeout():
    return subprocess.TimeoutExpired('helper', 45)


def _connection_exit():
    return subprocess.CompletedProcess([], remote.CONNECTION_EXIT, '', 'ssh failed')


@pytest.mark.parametrize('reachable', [True, False])
@pytest.mark.parametrize('first', [_timeout, _connection_exit], ids=['timeout', 'connection_exit'])
def test_start_timeout_checks_connection_and_retries_once(helper, spawn_fn, spawns, monkeypatch, reachable, first):
    conn, _ = helper
    _running(conn, 16, 'busy')
    task = _card(conn, 'slow', 'builder')
    for attempt in (1, 2):
        _tick(conn, spawn_fn)
        assert spawns == [task] * attempt
        card = kb.get_task(conn, task)
        assert card
        params = dict(task_id=task, run_id=card.current_run_id, claim_lock=card.claim_lock)
        calls = Mock(side_effect=[first(),
                                  subprocess.CompletedProcess([], 0 if reachable else 255)])
        tokens = {'TEST_REMOTE_TOKEN', 'GH_TOKEN', 'GITHUB_TOKEN', 'LC_HERMES_GH_TOKEN'}
        with monkeypatch.context() as patch:
            for name in tokens:
                patch.setenv(name, 'remote-only')
            patch.setattr(subprocess, 'run', calls)
            assert not remote.prepare_run(params, conn.execute('PRAGMA database_list').fetchone()[2])
        assert calls.call_count == 2
        probe = calls.call_args
        assert probe.args[0][0] == 'ssh' and probe.args[0][-2:] == ['u@h', 'true']
        assert 0 < probe.kwargs['timeout'] <= 5
        # The helper never said whether this card may have a token.
        assert probe.kwargs['env'] and not tokens & probe.kwargs['env'].keys()
        assert bool(remote.remote_places(conn).paused) is not reachable
        _sweep(conn, params, monkeypatch)
        conn.execute("UPDATE task_events SET created_at=created_at-601 WHERE kind='remote_commands'")
    for _ in range(4):
        _tick(conn, spawn_fn)
    assert spawns == [task, task]
    with kb.write_txn(conn):
        kb._append_event(conn, task, 'edited', {'fields': ['body']})
    assert _may_start(conn, task)


def test_budget_expired_before_reservation_is_untried(helper, spawn_fn, spawns, monkeypatch):
    conn, _ = helper
    _running(conn, 16, 'busy')
    task = _card(conn, 'slow', 'builder')
    _tick(conn, spawn_fn)
    card = kb.get_task(conn, task)
    assert card
    run = dict(task_id=task, run_id=card.current_run_id)
    with monkeypatch.context() as patch:
        patch.setattr(remote, 'time', SimpleNamespace(monotonic=Mock(side_effect=[0, 91])))
        assert not _prepare(conn, task, monkeypatch, 0)
    assert latest(conn, run).get('untried') == ['mac']
    assert not remote.remote_places(conn).paused
    _sweep(conn, run, monkeypatch)
    assert _may_start(conn, task)


def test_first_try_losing_the_slot_race_leaves_every_machine_untried(helper, spawn_fn, spawns, monkeypatch):
    conn, cfg = helper
    _running(conn, 16, 'busy')
    cfg['machines'][0]['max_running_by_profile'] = limits = {'builder': 1}
    task = _card(conn, 'race', 'builder')
    _tick(conn, spawn_fn)
    assert spawns == [task]
    card = kb.get_task(conn, task)
    assert card
    run = dict(task_id=task, run_id=card.current_run_id)
    limits['builder'] = 0  # another claim took the place between dispatch and reservation
    assert not _prepare(conn, task, monkeypatch, 0)
    _sweep(conn, run, monkeypatch)
    assert latest(conn, run)['untried'] == [cfg['machines'][0]['name']]
    limits['builder'] = 1
    assert _may_start(conn, task)


def test_broken_connection_gets_one_retry_after_the_pause(helper, spawn_fn, spawns, monkeypatch):
    conn, _ = helper
    _running(conn, 16, 'busy')
    task = _card(conn, 'down', 'builder')
    for attempt in (1, 2):
        _tick(conn, spawn_fn)
        assert spawns == [task] * attempt
        card = kb.get_task(conn, task)
        assert card
        run = dict(task_id=task, run_id=card.current_run_id)
        assert not _prepare(conn, task, monkeypatch, 5)
        _sweep(conn, run, monkeypatch)
        assert not _may_start(conn, task)  # paused
        conn.execute("UPDATE task_events SET created_at=created_at-601 WHERE kind='remote_commands'")
    for _ in range(4):
        _tick(conn, spawn_fn)
    assert spawns == [task, task]
    with kb.write_txn(conn):
        kb._append_event(conn, task, 'edited', {'fields': ['body']})
    assert _may_start(conn, task)


def test_unsupported_machine_exit_six_stays_a_refusal(helper, spawn_fn, spawns, monkeypatch):
    conn, _ = helper
    _running(conn, 16, 'busy')
    task = _card(conn, 'skip', 'builder')
    _tick(conn, spawn_fn)
    card = kb.get_task(conn, task)
    assert card
    assert not _prepare(conn, task, monkeypatch, 6)
    _sweep(conn, dict(task_id=task, run_id=card.current_run_id), monkeypatch)
    assert not _may_start(conn, task)
