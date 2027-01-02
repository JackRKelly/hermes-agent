"""Real claims across ticks; only the worker and preparation executable are fake."""
import json
import subprocess
from unittest.mock import Mock

import pytest

from hermes_cli import kanban_caps, kanban_db as kb, kanban_db_dispatch as dispatch, kanban_remote_commands as remote
from hermes_cli.kanban_cpu_guard import CpuTick
from tests.hermes_cli.test_kanban_cpu_guard import POLICY
from tests.hermes_cli.test_kanban_remote_commands import _sweep
from tests.hermes_cli.test_kanban_urgent_lane import _card, _running, _tick

pytest_plugins = ['tests.hermes_cli.test_kanban_urgent_lane']


@pytest.fixture
def fleet(kanban_home, monkeypatch):
    cfg = dict(enabled=True, profiles=['builder'], max_total=18, prepare='helper', github_token_env='TEST_REMOTE_TOKEN',
               machines=[dict(name='mac', host='h', user='u', max_running=1)])
    monkeypatch.setattr(remote, '_config', lambda: cfg)
    monkeypatch.setenv('HERMES_PROFILE', 'builder')
    with remote.connect_closing() as conn:
        yield conn, cfg


def _event(conn, task, **data):
    with kb.write_txn(conn):
        kb._append_event(conn, task, 'remote_commands', data, run_id=kb.get_task(conn, task).current_run_id)


def _prepare(conn, task, monkeypatch, code):
    card = kb.get_task(conn, task)
    params = dict(task_id=task, run_id=card.current_run_id, claim_lock=card.claim_lock)
    with monkeypatch.context() as patch:
        helper = Mock(return_value=subprocess.CompletedProcess([], code, '{"cwd":"/work","env":{}}', 'busy'))
        if code is None:
            helper.side_effect = subprocess.TimeoutExpired('helper', 1)
        patch.setattr(subprocess, 'run', helper)
        return remote.prepare_run(params, conn.execute('PRAGMA database_list').fetchone()[2])


def test_full_main_refusal_and_pause(fleet, spawn_fn, spawns, monkeypatch):
    conn, _ = fleet
    _running(conn, 16, 'busy')
    _card(conn, 'local', priority=20)
    for i in range(80):
        _card(conn, str(i), 'builder')
    _tick(conn, spawn_fn)
    assert len(spawns) == 1 and kb._latest_event(conn, spawns[0], 'remote_only')
    assert not _prepare(conn, spawns[0], monkeypatch, 5)
    _sweep(conn, dict(task_id=spawns[0], run_id=kb.get_task(conn, spawns[0]).current_run_id), monkeypatch)
    _tick(conn, spawn_fn)
    assert len(spawns) == 1
    line = kanban_caps.caps_snapshot()['places']
    assert 'total 16/18' in line and 'mac 0/1' in line and 'paused until' in line
    conn.execute("UPDATE task_events SET created_at=created_at-601 WHERE kind='remote_commands'")
    _tick(conn, spawn_fn)
    assert len(spawns) == 2


def test_other_board_and_reload(fleet, spawn_fn, spawns):
    conn, cfg = fleet
    kb.create_board('second')
    with remote.connect_closing(board='second') as second:
        task, = _running(second, 1, 'builder')
        _event(second, task, machine='mac', cwd='/work')
    local = _card(conn, 'local')
    cfg['max_total'] = 1
    _tick(conn, spawn_fn, max_in_progress=1)
    assert not spawns
    cfg['max_total'] = 2
    _tick(conn, spawn_fn, max_in_progress=1)
    assert spawns == [local]


def test_profile_pending_and_placed(fleet, spawn_fn, spawns):
    conn, cfg = fleet
    cfg['machines'][0]['max_running'] = 2
    pending, = _running(conn, 1, 'builder')
    first = _card(conn, 'first', 'builder', priority=1)
    second = _card(conn, 'second', 'builder')
    _tick(conn, spawn_fn, max_in_progress_per_profile=1)
    assert spawns == [first] and kb._latest_event(conn, first, 'remote_only')
    _event(conn, pending, machine='mac', cwd='/work')
    _tick(conn, spawn_fn, max_in_progress_per_profile=1)
    assert spawns == [first, second] and not kb._latest_event(conn, second, 'remote_only')


@pytest.mark.parametrize('total', [2, 3])
def test_review(fleet, spawn_fn, spawns, total):
    conn, cfg = fleet
    cfg['max_total'] = total
    _running(conn, 1, 'busy')
    _card(conn, 'local', priority=3)
    build = _card(conn, 'build', 'builder', priority=2)
    review = _card(conn, 'review', 'reviewer', status='review')
    _tick(conn, spawn_fn, max_in_progress=2)
    assert spawns == ([review] if total == 2 else [build, review])
    assert f'total {total}/{total}' in kanban_caps.caps_snapshot()['places']
    if total == 3:
        assert kb._latest_event(conn, build, 'remote_only')


def _returning(conn):
    tid, = _running(conn, 1, 'builder')
    _event(conn, tid, machine='mac', cwd='/work', keeps_work=True)
    kb.block_task(conn, tid, reason='pause')
    kb.unblock_task(conn, tid)
    return tid


@pytest.mark.parametrize('release', ['disabled', 'free', 'timeout'])
@pytest.mark.parametrize('active', [True, False])
def test_wait(fleet, spawn_fn, spawns, release, active):
    conn, cfg = fleet
    if not active:
        del cfg['max_total']
    task = _returning(conn)
    busy, = _running(conn, 1, 'builder')
    _event(conn, busy, machine='mac', cwd='/work')
    for _ in range(4):
        _tick(conn, spawn_fn)
    assert not spawns and kb.get_task(conn, task).status == 'ready'
    waits = conn.execute("SELECT payload FROM task_events WHERE kind='remote_wait'").fetchall()
    assert len(waits) == 1 and json.loads(waits[0][0])['reason'] == 'waiting for a place on mac'
    if release == 'disabled':
        cfg['machines'][0]['enabled'] = False
    elif release == 'free':
        kb.block_task(conn, busy, reason='done')
    else:
        conn.execute("UPDATE task_events SET created_at=created_at-1800 WHERE kind='remote_wait'")
    _tick(conn, spawn_fn)
    assert spawns == [task]


def test_race(fleet, spawn_fn, monkeypatch):
    conn, cfg = fleet
    task = _returning(conn)
    _tick(conn, spawn_fn)
    cfg['machines'][0]['max_running'] = 0
    assert not _prepare(conn, task, monkeypatch, 4)
    assert json.loads(kb._latest_event(conn, task, 'worker_stopped')[0])['cause'] == 'waiting for a place on mac'


@pytest.mark.parametrize('code', [None, 1, 5, 3])
def test_machine_failures(fleet, monkeypatch, code):
    conn, cfg = fleet
    task, = _running(conn, 1, 'builder')
    assert _prepare(conn, task, monkeypatch, code)
    cfg['machines'].append(dict(cfg['machines'][0], name='other'))
    row = dict(assignee='builder', id='fresh')
    assert remote.remote_places(conn).eligible(row)
    cfg['machines'].pop()
    assert remote.remote_places(conn).eligible(row) == (code not in (None, 5))
    assert ('paused until' in kanban_caps.caps_snapshot()['places']) == (code in (None, 5))
    next_task, = _running(conn, 1, 'builder')
    assert _prepare(conn, next_task, monkeypatch, 0)
    kb.block_task(conn, next_task, reason='done')
    assert remote.remote_places(conn).eligible(row)


@pytest.mark.parametrize('code', [4, None, -9, 6, 5])
def test_only_machine_failure_pauses_retained(fleet, spawn_fn, monkeypatch, code):
    conn, cfg = fleet
    task = _returning(conn)
    _tick(conn, spawn_fn)
    if code == 5:
        # Even on the restoration path an explicit machine failure is authoritative.
        cfg['machines'][0]['max_running'] = 0
    assert not _prepare(conn, task, monkeypatch, code)
    row = kb._latest_event(conn, task, 'remote_commands')
    assert row
    event = json.loads(row[0])
    assert event['machine'] == 'mac' and event['keeps_work']
    assert event.get('unavailable', []) == (['mac'] if code == 5 else [])
    assert ('mac' in remote.remote_places(conn).paused) == (code == 5)


@pytest.mark.parametrize('bad', [None, [], {'builder': -1}, {'builder': True}, {'builder': 1.5},
                                 {'builder': '1'}, {'': 1}, {1: 2}])
def test_bad_profile_limits(fleet, bad):
    conn, cfg = fleet
    cfg['machines'][0]['max_running_by_profile'] = bad
    assert remote.remote_places(conn) is None


def test_full_lanes_allow_five_of_each_elsewhere(fleet, spawn_fn, spawns):
    conn, cfg = fleet
    cfg['profiles'].append('reviewer')
    cfg['machines'][0].update(max_running=12, max_running_by_profile={'reviewer': 5, 'builder': 5})
    for profile in cfg['profiles']:
        local, = _running(conn, 1, profile)
        _event(conn, local, machine=None, reason='local')
        for i in range(6):
            _card(conn, str(i), profile, priority=int(profile == 'builder'))
    _tick(conn, spawn_fn, max_in_progress=2, max_in_progress_per_profile=1)
    assert len(spawns) == 10
    assert all(kb._latest_event(conn, t, 'remote_only') for t in spawns)
    assert 'mac 10/12 (reviewer 5/5, builder 5/5)' in kanban_caps.caps_snapshot()['places']


def test_retained_profile_wait(fleet):
    conn, cfg = fleet
    cfg['profiles'].append('reviewer')
    cfg['machines'][0].update(max_running=3, max_running_by_profile={'builder': 1})
    task = _returning(conn)
    busy, = _running(conn, 1, 'builder')
    _event(conn, busy, machine='mac', cwd='/work', keeps_work=True)
    places = remote.remote_places(conn)
    assert places.waiting(task, 'builder', False)
    assert not places.eligible(dict(id=task, assignee='builder'))
    assert places.eligible(dict(id='other', assignee='reviewer'))
    kb.block_task(conn, busy, reason='done')
    assert not remote.remote_places(conn).waiting(task, 'builder', False)
    cfg['machines'][0]['max_running_by_profile']['builder'] = 0
    assert remote.remote_places(conn).waiting(task, 'builder', False)


def test_pressure(fleet, spawn_fn, spawns, monkeypatch):
    conn, _ = fleet
    _running(conn, 16, 'busy')
    _card(conn, 'local')
    build = _card(conn, 'build', 'builder')
    monkeypatch.setattr(dispatch, '_memory_pressure_level', lambda: 'critical')
    _tick(conn, spawn_fn, cpu_tick=CpuTick(POLICY, 10))
    assert not spawns
    monkeypatch.setattr(dispatch, '_memory_pressure_level', lambda: 'ok')
    _tick(conn, spawn_fn, cpu_tick=CpuTick(POLICY, 10), max_in_progress=17)
    assert spawns == [build] and kb._latest_event(conn, build, 'remote_only')
    assert 'total 17/18' in kanban_caps.caps_snapshot()['places']


def test_live_setting(kanban_home, monkeypatch, spawn_fn, spawns, caplog):
    monkeypatch.setattr(remote, 'get_default_hermes_root', lambda: kanban_home)
    cfg: dict = dict(enabled=True, profiles=['builder'], prepare='helper', github_token_env='TEST_REMOTE_TOKEN',
               machines=[dict(name='mac', host='h', user='u', max_running=1)])
    with remote.connect_closing() as conn:
        _running(conn, 1, 'busy')
        task = _card(conn, 'build', 'builder')
        for value in (True, -1, '2', 1.5, 1, 2):
            cfg['max_total'] = value
            (kanban_home / 'config.yaml').write_text(json.dumps({'kanban': {'remote_commands': cfg}}))
            _tick(conn, spawn_fn, max_in_progress=1)
            assert spawns == ([task] if value == 2 else [])
        assert sum('remote_commands.max_total' in message for message in caplog.messages) == 1


def test_unstartable_local_review(fleet, spawn_fn, spawns):
    conn, cfg = fleet
    cfg['max_total'] = 2
    _running(conn, 1, 'busy')
    build = _card(conn, 'build', 'builder', priority=2)
    _card(conn, 'review', 'reviewer', status='review')
    _tick(conn, spawn_fn, max_in_progress=1)
    assert spawns == [build]


def test_query_count_is_flat(fleet):
    """The per-tick read cost must not grow with the number of ready cards."""
    conn, _ = fleet

    def queries(n):
        ids = [_card(conn, f'flat{n}-{i}', 'builder') for i in range(n)]
        for task in ids:
            # One failed try on an earlier run, as after a busy machine.
            with kb.write_txn(conn):
                run = kb.get_task(conn, task).current_run_id
                kb._append_event(conn, task, 'remote_commands', dict(machine='mac', keeps_work=True, reason='x'), run_id=run)
        seen = []
        conn.set_trace_callback(seen.append)
        places = remote.remote_places(conn)
        for task in ids:
            places.waiting(task, 'builder', True)
            places.eligible(dict(assignee='builder', id=task))
        conn.set_trace_callback(None)
        return len(seen)

    assert queries(30) <= queries(3) + 1


def test_taken_place_is_not_a_pause(fleet, spawn_fn, monkeypatch):
    conn, cfg = fleet
    task = _returning(conn)
    _tick(conn, spawn_fn)
    cfg['machines'][0]['max_running'] = 0
    assert not _prepare(conn, task, monkeypatch, 4)
    event = json.loads(kb._latest_event(conn, task, 'remote_commands')[0])
    assert 'unavailable' not in event and not remote.remote_places(conn).paused


@pytest.mark.parametrize('hold', ['wait', 'total', 'main', 'profile'])
def test_log_only_on_change(fleet, spawn_fn, caplog, hold):
    conn, cfg = fleet
    if hold == 'wait':
        task = _returning(conn)
        busy, = _running(conn, 1, 'builder')
        _event(conn, busy, machine='mac', cwd='/work')
    else:
        if hold == 'total':
            cfg['max_total'] = 1
        _running(conn, 1, 'engineering')
        task = _card(conn, 'local')
    cap = 1 if hold == 'main' else 16
    with caplog.at_level('INFO', logger='hermes_cli.kanban_db_dispatch_caps'):
        for count in (1, 2):
            for _ in range(10):
                _tick(conn, spawn_fn, max_in_progress=cap, max_in_progress_per_profile=1)
            card = kb.get_task(conn, task)
            assert card and card.status == 'ready'
            lines = [m for m in caplog.messages if m.startswith('kanban dispatch: main Mac')]
            assert len(lines) == count
            assert f"total {count}/{cfg['max_total']}" in lines[-1]
            if count == 1:
                _running(conn, 1, 'other')


@pytest.mark.parametrize('busy', [7, 16])
def test_cpu_hold_order_and_one_place(fleet, spawn_fn, spawns, busy):
    """In a CPU hold the one ordinary start goes to the top card; one free place takes one card.

    ``busy=16`` is the full main Mac: the remote_only start must still happen.
    """
    conn, _ = fleet
    _running(conn, busy, 'busy')
    top = _card(conn, 'top', priority=9999)
    _card(conn, 'review', 'reviewer', priority=9050, status='review')
    builders = [_card(conn, str(i), 'builder', priority=3 - i) for i in range(3)]
    _tick(conn, spawn_fn, cpu_tick=CpuTick(POLICY, busy + 10))
    assert builders[0] in spawns and len(spawns) == (2 if busy == 7 else 1)
    assert kb._latest_event(conn, builders[0], 'remote_only')
    assert (top in spawns) == (busy == 7)
