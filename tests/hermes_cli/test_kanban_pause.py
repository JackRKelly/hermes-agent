"""Board pause: nothing starts while paused, and nothing else about the board changes.

Regression for the Dec 31 failures: cards kept starting on a paused queue (refills in every lane,
a tick that had already read its rows, a reviewer lost on a review card, a scheduled wake).
"""
import json
import os
import sqlite3
from pathlib import Path

import pytest

from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER
from cron import jobs
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as dispatch
from hermes_cli import kanban_db_health as health
from hermes_cli import kanban_db_workspace as kbw
from hermes_cli import kanban_pause
from hermes_cli.kanban import run_slash
from tests.hermes_cli.test_kanban_approved_send_lane import _send
from tests.hermes_cli.test_kanban_reply_handoff import LANES, draft
from tests.hermes_cli.test_kanban_urgent_lane import _mark


@pytest.fixture
def home(tmp_path, monkeypatch, all_assignees_spawnable):
    home = tmp_path / '.hermes'
    home.mkdir()
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    for key in ('HERMES_KANBAN_TASK', DELEGATED_CHILD_ENV_MARKER, 'HERMES_KANBAN_DB', 'HERMES_KANBAN_BOARD'):
        monkeypatch.delenv(key, raising=False)
    for key in ('HERMES_HOME', 'HERMES_KANBAN_HOME'):
        monkeypatch.setenv(key, str(home))
    monkeypatch.setattr(dispatch, '_memory_pressure_level', lambda *a: 'normal')
    monkeypatch.setattr(dispatch, 'review_dispatch_enabled', lambda: True)
    return home


@pytest.fixture
def db(home):
    with kbc.connect_closing() as conn:
        yield conn


def card(db, status='ready', **kw):
    tid = kb.create_task(db, title='build', assignee='engineering', **kw)
    if status != 'ready':
        db.execute('UPDATE tasks SET status=? WHERE id=?', (status, tid))
        db.commit()
    return tid


def tick(db, **kw):
    started = []
    kw.setdefault('max_in_progress', 100)
    dispatch.dispatch_once(db, spawn_fn=lambda task, workspace: started.append(task.id), fast_lane=LANES, **kw)
    return started


def rows(db):
    return [tuple(r) for r in db.execute('SELECT * FROM tasks ORDER BY id')]


def state():
    return json.loads(run_slash('pause --status --json'))


@pytest.mark.parametrize('limit', [None, 1, 0])
def test_no_refill_in_any_lane(db, limit):
    kb.create_task(db, title='unassigned')
    for n in range(12):
        card(db, priority=n)
    _mark(db, card(db))
    _send(db)
    draft(db, customer=True)
    review = card(db, 'review')
    card(db, 'scheduled')
    before = rows(db)
    run_slash('pause')
    for _ in range(3):
        assert tick(db, max_in_progress_per_profile=limit, default_assignee='engineering') == []
    assert not dispatch.dispatch_once(db, dry_run=True, default_assignee='engineering').auto_assigned_default
    assert rows(db) == before
    run_slash('resume')
    assert rows(db) == before
    assert review in tick(db)
    assert kb.get_task(db, review).assignee == 'engineering'


def test_claim_refused_after_a_tick_read_its_rows(db):
    tid = card(db)
    seen = dispatch._dispatch_rows(db, include_review=True)
    assert [r['id'] for r in seen] == [tid]
    events = db.execute('SELECT count(*) FROM task_events').fetchone()[0]
    before = rows(db)
    run_slash('pause')
    assert kb.claim_task(db, tid) is None
    review = card(db, 'review')
    assert kb.claim_review_task(db, review) is None
    assert [r for r in rows(db) if r[0] == tid] == [r for r in before if r[0] == tid]
    assert db.execute('SELECT count(*) FROM task_events').fetchone()[0] == events + 1  # only the new card's event


def test_stale_tick_cannot_assign_or_drop_a_provider_override(db, home):
    from hermes_cli.kanban_db_preclaim import claim_routed
    from tests.hermes_cli.test_kanban_override_policy import POLICY_EMPTY

    unassigned = kb.create_task(db, title='unassigned')
    tid = card(db, model_override='some-model', provider_override='venice')
    (home / 'config.yaml').write_text(POLICY_EMPTY)
    before = rows(db)
    run_slash('pause')
    assert not dispatch._apply_default_assignee(db, unassigned, 'engineering', dry_run=False)
    assert claim_routed(db, tid, 'engineering', 'ready', ttl_seconds=None) is None
    assert rows(db) == before
    run_slash('resume')
    assert dispatch._apply_default_assignee(db, unassigned, 'engineering', dry_run=False)
    assert claim_routed(db, tid, 'engineering', 'ready', ttl_seconds=None) is not None
    assert kb.get_task(db, tid).model_override is None


def test_resume_after_skipped_backstop_requires_a_fresh_claim(db, home, monkeypatch):
    from hermes_cli import kanban_override_policy as policy
    from hermes_cli.kanban_db_preclaim import claim_routed
    from tests.hermes_cli.test_kanban_override_policy import POLICY_EMPTY

    tid = card(db, model_override='some-model', provider_override='venice')
    (home / 'config.yaml').write_text(POLICY_EMPTY)
    run_slash('pause')
    backstop = policy.backstop_override

    def resume_after_skip(*args):
        result = backstop(*args)
        assert result is False
        run_slash('resume')
        return result

    with monkeypatch.context() as race:
        race.setattr(policy, 'backstop_override', resume_after_skip)
        assert claim_routed(db, tid, 'engineering', 'ready', ttl_seconds=None) is None
    assert kanban_pause.read(db) is None
    assert kb.get_task(db, tid).status == 'ready'
    assert kb.get_task(db, tid).provider_override == 'venice'
    assert claim_routed(db, tid, 'engineering', 'ready', ttl_seconds=None) is not None
    assert kb.get_task(db, tid).provider_override is None


def test_unblock_from_another_process_does_not_start_the_card(db):
    tid = card(db)
    assert kb.schedule_task(db, tid, reason='ci wait')
    run_slash('pause')
    with kbc.connect_closing() as other:  # a CI-wait waker already running in another process
        assert kb.unblock_task(other, tid)
    assert kb.get_task(db, tid).status == 'ready'
    assert tick(db) == []
    assert kb.claim_task(db, tid) is None
    run_slash('resume')
    assert tick(db) == [tid]


def test_promotion_continues_and_the_card_starts_after_resume(db):
    parent, child = card(db), card(db, status='todo')
    kb.link_tasks(db, parent, child)
    run_slash('pause')
    with db:
        db.execute("UPDATE tasks SET status='done' WHERE id=?", (parent,))
    assert tick(db) == []
    assert kb.get_task(db, child).status == 'ready'  # the reclaim and promotion phase still ran
    run_slash('resume')
    assert tick(db) == [child]


def test_pick_starts_one_card_and_its_own_retry_and_review(db):
    parent, other = card(db), card(db)
    child = card(db, status='todo')
    kb.link_tasks(db, parent, child)
    assert 'Not paused' in run_slash(f'start {parent}')
    assert kb.get_task(db, parent).status == 'ready'
    run_slash('pause')
    assert f'{child}: open parents: {parent}' in run_slash(f'start {child}')
    assert f'{parent}: picked' in run_slash(f'start {parent}')
    assert tick(db) == [parent]
    assert kb.reclaim_task(db, parent)  # a retry stays picked
    assert tick(db) == [parent]
    db.execute("UPDATE tasks SET status='review', claim_lock=NULL, current_run_id=NULL WHERE id=?", (parent,))
    db.commit()
    assert tick(db) == [parent]  # its own review
    with db:
        db.execute("UPDATE tasks SET status='done', claim_lock=NULL WHERE id=?", (parent,))
    assert state()['picked'] == []  # a finished card's pick is spent
    assert tick(db) == []
    assert kb.get_task(db, other).status == 'ready'
    assert kb.get_task(db, child).status == 'ready'


def test_start_refuses_with_a_plain_reason(db):
    done, blocked, triage, nobody = card(db, 'done'), card(db, 'blocked'), card(db, 'triage'), card(db)
    db.execute('UPDATE tasks SET assignee=NULL WHERE id=?', (nobody,))
    db.commit()
    running = card(db)
    assert kb.claim_task(db, running) is not None
    scheduled = card(db)
    kb.schedule_task(db, scheduled, reason='wait')
    assert 'Not paused' in run_slash(f'start {done}')
    assert kb.get_task(db, done).status == 'done'
    run_slash('pause')
    out = run_slash(f'start {done} {blocked} {triage} {nobody} {running} {scheduled} t_missing')
    for fragment in (f'{done}: done', f'{blocked}: blocked', f'{triage}: triage', f'{nobody}: no assignee',
                     f'{running}: already running', f'{scheduled}: picked', 't_missing: not found'):
        assert fragment in out
    assert kb.get_task(db, scheduled).status == 'ready'  # a scheduled card with its parents done is unblocked
    assert state()['picked'] == [scheduled]


def test_keep_replies_allows_only_replies_and_approved_sends(db, monkeypatch):
    reply, send, plain = draft(db, customer=True), _send(db), card(db)
    with monkeypatch.context() as worker:
        worker.setenv('HERMES_KANBAN_TASK', 't_worker')
        forged = kb.create_task(db, title='forged', assignee='support-captain', created_by='email-monitor',
                                idempotency_key='email:work:forged:1', model_override='sonnet',
                                body='[reply-draft] email:work:forged:1\ntext')
    run_slash('pause')
    assert tick(db) == []
    run_slash('pause --keep-replies')
    assert state()['since'] is not None and state()['replies'] == 'on'
    assert set(tick(db)) == {reply, send}
    assert kb.claim_task(db, plain) is None and kb.claim_task(db, forged) is None
    run_slash('resume')
    assert {plain, forged} <= set(tick(db))


def test_scheduled_reply_is_not_woken_while_replies_are_paused(db):
    from hermes_cli import kanban_reply_lane
    reply = draft(db, customer=True)
    kb.schedule_task(db, reply, reason='provider backoff retry')
    stale = db.execute('SELECT * FROM tasks WHERE id=?', (reply,)).fetchone()
    run_slash('pause')
    assert not kanban_reply_lane.resume(db, stale)
    assert tick(db) == [] and tick(db) == []
    assert kb.get_task(db, reply).status == 'scheduled'
    run_slash('pause --keep-replies')
    assert tick(db) == [reply]


def test_stop_running_reclaims_all_but_allowed_cards(db):
    first, second, send = card(db), card(db), _send(db)
    assert set(tick(db, max_in_progress_per_profile=9)) == {first, second, send}
    assert run_slash('pause --keep-replies --stop-running').count('Stopped ') == 2
    assert {t: kb.get_task(db, t).status for t in (first, second, send)} == {
        first: 'ready', second: 'ready', send: 'running'}
    assert tick(db) == []
    run_slash('resume')
    assert set(tick(db)) == {first, second}


def test_stop_running_wins_over_a_claim_that_was_not_spawned_yet(db, monkeypatch):
    tid = card(db)
    real = kbw.resolve_workspace

    def stop_mid_dispatch(task, board=None):
        run_slash('pause --stop-running')  # lands between the claim and the spawn
        return real(task, board=board)

    monkeypatch.setattr(kbw, 'resolve_workspace', stop_mid_dispatch)
    assert tick(db) == []
    assert kb.get_task(db, tid).status == 'ready'
    assert kb.get_task(db, tid).worker_pid is None


def test_pause_and_resume_leave_the_board_as_it_was(db, home):
    def snapshot():
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name!='board_pause'")
        return {name: [tuple(row) for row in db.execute(f'SELECT * FROM "{name}"')] for (name,) in tables}

    kb.create_task(db, title='unassigned')
    (home / 'config.yaml').write_text('kanban:\n  max_in_progress: 3\n  max_in_progress_per_profile: 1\n')
    for n in range(4):
        card(db, priority=n)
    kb.schedule_task(db, card(db), reason='wait')
    config = (home / 'config.yaml').read_bytes()
    before = snapshot()
    run_slash('pause --reason "new Mac work" --intake off')
    run_slash('pause --keep-replies')
    assert tick(db, default_assignee='engineering') == []
    assert not dispatch.dispatch_once(db, dry_run=True, default_assignee='engineering').auto_assigned_default
    assert snapshot() == before
    run_slash('resume')
    assert snapshot() == before
    assert (home / 'config.yaml').read_bytes() == config
    assert state()['paused'] is False


def test_pause_again_keeps_since_and_picks(db):
    tid = card(db)
    run_slash('pause --reason one --keep-replies')
    run_slash(f'start {tid}')
    db.execute('UPDATE board_pause SET since=1000')
    db.commit()
    run_slash('pause --intake off')
    current = state()
    assert (current['since'], current['reason'], current['intake'], current['picked']) == (1000, 'one', 'off', [tid])
    assert current['replies'] == 'on'
    run_slash('pause --replies off')
    assert state() == {**current, 'replies': 'off'}


def test_start_racing_resume(db, monkeypatch):
    tid = card(db)
    run_slash('pause')
    get_task = kb.get_task

    def resume_first(*args, **kwargs):
        with kbc.connect_closing() as other, kb.write_txn(other):
            other.execute('DELETE FROM board_pause')
        return get_task(*args, **kwargs)

    monkeypatch.setattr(kb, 'get_task', resume_first)
    assert 'Not paused' in run_slash(f'start {tid}')
    assert not state()['paused']


def test_controls_are_refused_in_a_worker_and_a_delegated_child(db, monkeypatch, home):
    tid = card(db)
    for name, value in (('HERMES_KANBAN_TASK', 't_worker'), (DELEGATED_CHILD_ENV_MARKER, str(home))):
        with monkeypatch.context() as inside:
            inside.setenv(name, value)
            for text in ('pause', f'start {tid}', 'resume'):
                assert 'orchestrator-only' in run_slash(text)
            assert state()['paused'] is False  # --status still works, and nothing was changed
    run_slash('pause')
    with monkeypatch.context() as inside:
        inside.setenv('HERMES_KANBAN_TASK', 't_worker')
        assert 'orchestrator-only' in run_slash('resume')
        assert state()['paused'] is True


def test_sign_and_health_show_the_pause(db):
    for n in range(3):
        card(db)
    assert kanban_pause.summary(db) is None
    idle = health.build(db, dispatch={'bad_ticks': 5})
    assert idle['paused'] is None and idle['dispatch']['bad_ticks'] == 5
    run_slash('pause --reason "new Mac work"')
    held = health.build(db, dispatch={'bad_ticks': 5})
    assert held['paused']['waiting'] == 3 and held['dispatch']['bad_ticks'] == 0
    assert health._ready_spawnable(db) == 0 and not dispatch.has_spawnable_ready(db)
    for command in ('list', 'stats', 'caps', 'pause --status'):
        assert run_slash(command).startswith('PAUSED since'), command
    assert 'new Mac work. Intake on, replies paused, 0 picked, 3 waiting.' in run_slash('list')
    assert not run_slash('list --json').startswith('PAUSED')
    assert 'Intake jobs run again' not in run_slash('resume')
    assert not run_slash('list').startswith('PAUSED')


def _job(home, name, *, enabled=True, job_id=None):
    with jobs.use_cron_store(home):
        job = jobs.create_job(prompt=name, name=name, schedule='every 1h', model='fixture', deliver='local')
        stored = jobs.load_jobs()
        row = next(r for r in stored if r['id'] == job['id'])
        row['id'] = job_id or job['id']
        row['next_run_at'] = (jobs._hermes_now() - jobs.timedelta(seconds=30)).isoformat()
        row['enabled'] = enabled
        if not enabled:
            row['state'] = 'paused'
        # Otherwise the store's concurrent-create guard restores the old ID.
        jobs.save_jobs(stored, removed_ids={job['id']} if row['id'] != job['id'] else None)
    return row['id']


def _due(home):
    with jobs.use_cron_store(home):
        return {j['name'] for j in jobs.get_due_jobs()}


def test_intake_off_holds_listed_jobs_in_every_store(db, home):
    other = home / 'profiles' / 'other'
    other.mkdir(parents=True)
    (other / 'config.yaml').write_text('{}\n')
    intake, in_profile = _job(home, 'intake'), _job(other, 'intake-other')
    reply, off = _job(home, 'reply'), _job(home, 'off', enabled=False)
    _job(home, 'plain')
    (home / 'config.yaml').write_text(
        f'kanban:\n  pause:\n    intake_jobs: ["{intake}", "{in_profile}", "{off}"]\n    reply_jobs: ["{reply}"]\n')
    run_slash('pause')  # intake on: cards are recorded, the jobs keep running
    assert _due(home) == {'intake', 'reply', 'plain'}
    run_slash('pause --intake off')
    assert _due(home) == {'plain'} and _due(other) == set()
    current = state()
    assert {j['name'] for j in current['jobs_held']} == {'intake', 'intake-other', 'reply'}
    assert [j['name'] for j in current['jobs_off']] == ['off'] and current['jobs_off'][0]['profile'] == 'default'
    assert {j['profile'] for j in current['jobs_held']} == {'default', 'other'}
    run_slash('pause --keep-replies')
    assert _due(home) == {'plain', 'reply'}
    with jobs.use_cron_store(home):  # the scan never touched the held job
        assert next(j for j in jobs.load_jobs() if j['id'] == intake)['enabled'] is True
    out = run_slash('resume')
    assert 'Still off: off' in out and 'Intake jobs run again' in out
    assert _due(home) == {'intake', 'reply', 'plain'} and _due(other) == {'intake-other'}
    with jobs.use_cron_store(home):
        assert next(j for j in jobs.load_jobs() if j['id'] == off)['enabled'] is False  # never switched on


def test_numeric_job_ids_in_yaml_hold_only_the_listed_jobs(db, home):
    intake = _job(home, 'intake', job_id='574609305955')
    reply = _job(home, 'reply', job_id='012345670123')
    off = _job(home, 'off', enabled=False, job_id='001234567890')
    exp = _job(home, 'exp', job_id='12345e678901')
    zero = _job(home, 'zero', job_id='0e1234567890')
    short = _job(home, 'short', job_id='1234567')
    _job(home, 'plain', job_id='574609305956')
    (home / 'config.yaml').write_text(
        f'kanban:\n  pause:\n    intake_jobs: [{intake}, "{off}", {exp}, {zero}, {short}]\n    reply_jobs: [{reply}]\n')
    run_slash('pause --intake off')
    assert _due(home) == {'plain'}
    current = state()
    assert {j['id'] for j in current['jobs_held']} == {intake, reply, exp, zero, short}
    assert [j['id'] for j in current['jobs_off']] == [off]
    run_slash('pause --keep-replies')
    assert _due(home) == {'plain', 'reply'}
    run_slash('resume')
    assert _due(home) == {'intake', 'plain', 'reply', 'exp', 'zero', 'short'}


@pytest.mark.parametrize(('entry', 'parsed'), [
    ('{x: value}', "{'x': 'value'}"), ('[nested]', "['nested']"), ('true', 'True'), ('null', 'None'),
    ('typo, typo', 'typo'),
])
def test_unmatched_entry_warns_once_without_affecting_other_jobs(db, home, entry, parsed):
    _job(home, 'listed', job_id='aaaaaaaaaaaa')
    _job(home, 'plain', job_id='bbbbbbbbbbbb')
    (home / 'config.yaml').write_text(f'kanban:\n  pause:\n    intake_jobs: [aaaaaaaaaaaa, aaaaaaaaaaaa, {entry}]\n')
    for command in ('pause --intake off', 'pause --status'):
        lines = run_slash(command).splitlines()
        assert [line for line in lines if 'matches no job' in line] == [f'Listed but matches no job: {parsed}']
    assert _due(home) == {'plain'}
    assert [j['name'] for j in state()['jobs_held']] == ['listed']


def test_an_entry_that_matches_no_job_is_printed(db, home):
    _job(home, 'listed', job_id='aaaaaaaaaaaa')
    (home / 'config.yaml').write_text('kanban:\n  pause:\n    intake_jobs: [aaaaaaaaaaaa, typo000000, 12345e678901]\n')
    out = run_slash('pause --intake off')
    warning = 'Listed but matches no job: typo000000, inf (an unquoted ID read as a number: quote it)'
    assert warning in out
    assert warning in run_slash('pause --status')
    assert 'matches no job' not in run_slash('pause --status --json')
    assert 'matches no job' not in run_slash('resume')


def test_a_number_entry_holds_every_job_that_reads_to_the_same_number(db, home, monkeypatch):
    from unittest.mock import Mock
    # A stray generated ID would also read to infinity and pollute the held set.
    monkeypatch.setattr(jobs, 'uuid', Mock(uuid4=lambda: Mock(hex='46e187930152')))
    one = _job(home, 'one', job_id='12345e678901')
    two = _job(home, 'two', job_id='67890e111111')
    _job(home, 'other', job_id='574609305956')
    with jobs.use_cron_store(home):
        assert sorted(j['id'] for j in jobs.load_jobs()) == sorted([one, two, '574609305956'])
    (home / 'config.yaml').write_text(f'kanban:\n  pause:\n    intake_jobs: [{one}]\n')
    run_slash('pause --intake off')
    assert _due(home) == {'other'}  # fails safe: the second id reads to the same inf
    assert {j['id'] for j in state()['jobs_held']} == {one, two}


def test_unreadable_pause_state_lets_the_jobs_run(db, home, monkeypatch):
    intake = _job(home, 'intake')
    (home / 'config.yaml').write_text(f'kanban:\n  pause:\n    intake_jobs: ["{intake}"]\n')
    run_slash('pause --intake off')
    assert _due(home) == set()

    def broken(board=None):
        raise sqlite3.OperationalError('database is locked')

    monkeypatch.setattr(kanban_pause, '_existing', broken)
    assert _due(home) == {'intake'}


def test_the_gateway_loop_holds_decomposing_and_outlives_an_unreadable_board(db, home, monkeypatch):
    """A board whose file is broken costs only itself: the healthy board still gets its tick."""
    from hermes_cli import kanban_decompose
    from tests.gateway.test_kanban_dispatcher_restart_stop import GO, _run_watcher

    tid, listed, started, real = card(db), [], [], dispatch.dispatch_once
    kb.create_board('broken', name='broken')
    kb.kanban_db_path('broken').write_text('not sqlite')
    monkeypatch.setattr(kanban_decompose, 'list_triage_ids',
                        lambda: listed.append(os.environ['HERMES_KANBAN_BOARD']) or [])
    monkeypatch.setattr(dispatch, 'dispatch_once', lambda conn, **kw: real(
        conn, spawn_fn=lambda task, workspace: started.append(task.id), **kw))

    run_slash('pause')
    _run_watcher(monkeypatch, [GO])
    assert (listed, started) == ([], [])

    run_slash('resume')
    _run_watcher(monkeypatch, [GO])
    assert (listed, started) == (['default'], [tid])
