"""A person's queued message runs before Kanban wakes queued ahead of it, and before nothing else.

The store tests drive ``admit_session_input`` / ``claim_session_input`` / ``cancel_session_input`` over
a real SQLite file; the authority test runs the real runner, adapter and drain with a stand-in turn."""
import asyncio
import json

import pytest

from hermes_state import SessionDB
from hermes_state_runtime import (
    admit_session_input, begin_runtime_epoch, cancel_session_input, claim_session_input,
    recover_session_inputs, settle_session_input,
)
from tests.waiting import async_wait_until

KEY = 'agent:main:telegram:dm:1'


def _wake(db, epoch, n):
    return admit_session_input(db, epoch=epoch, principal_id='automation:' + KEY, session_id='s',
                               request_id=json.dumps(['kanban-wake', KEY, f'w{n}']), payload={'text': f'wake{n}'})


def _auto(db, epoch, producer, n):
    return admit_session_input(db, epoch=epoch, principal_id='automation:' + KEY, session_id='s',
                               request_id=json.dumps([producer, KEY, f'{producer}{n}']), payload={'text': f'{producer}{n}'})


def _person(db, epoch, text, request_id=None):
    return admit_session_input(db, epoch=epoch, principal_id='messaging:["p","telegram","1",null,"1"]',
                               session_id='s', request_id=request_id or text, payload={'text': text})


@pytest.fixture
def store(tmp_path):
    db = SessionDB(tmp_path / 'state.db')
    db.create_session('s', source='telegram')
    epoch = begin_runtime_epoch(db, instance_id='first')
    # A running turn first, so everything below queues behind it.
    _person(db, epoch, 'running')
    running = claim_session_input(db, epoch=epoch, session_id='s')
    yield db, epoch, running
    db.close()


def _drain(db, epoch, running):
    """Settle the running claim, then claim and settle until the FIFO is empty; the claimed texts."""
    order, row = [], running
    while row:
        settle_session_input(db, epoch=epoch, admission_id=row['admission_id'], generation=row['generation'],
                             outcome='completed')
        row = claim_session_input(db, epoch=epoch, session_id='s')
        if row:
            order.append(row['payload']['text'])
    return order


def test_person_passes_queued_wakes_and_wakes_keep_their_order(store):
    db, epoch, running = store
    _wake(db, epoch, 1), _wake(db, epoch, 2)
    _person(db, epoch, 'hello')
    assert _drain(db, epoch, running) == ['hello', 'wake1', 'wake2']


def test_people_keep_their_order(store):
    db, epoch, running = store
    _wake(db, epoch, 1)
    _person(db, epoch, 'first'), _wake(db, epoch, 2), _person(db, epoch, 'second')
    assert _drain(db, epoch, running) == ['first', 'second', 'wake1', 'wake2']


@pytest.mark.parametrize('producer', ['completion', 'heartbeat', 'delegation', 'goal', 'loop-tick'])
def test_other_automation_ahead_of_a_person_is_not_passed(store, producer):
    db, epoch, running = store
    _wake(db, epoch, 1)
    _auto(db, epoch, producer, 1)
    _person(db, epoch, 'hello')
    assert _drain(db, epoch, running) == ['wake1', producer + '1', 'hello']


def test_wake_behind_other_automation_is_not_reordered_by_a_later_person(store):
    db, epoch, running = store
    _auto(db, epoch, 'completion', 1), _wake(db, epoch, 1), _person(db, epoch, 'hello')
    assert _drain(db, epoch, running) == ['completion1', 'hello', 'wake1']


def test_text_starting_with_kanban_is_still_a_person(store):
    db, epoch, running = store
    _wake(db, epoch, 1)
    _person(db, epoch, '[kanban] Task t_1 completed. please look')
    assert _drain(db, epoch, running) == ['[kanban] Task t_1 completed. please look', 'wake1']


def test_a_wake_with_a_person_looking_request_id_under_automation_principal_is_a_wake(store):
    """Class comes from the stored principal and request id, not from what the text says."""
    db, epoch, running = store
    admit_session_input(db, epoch=epoch, principal_id='automation:' + KEY, session_id='s',
                        request_id=json.dumps(['kanban-wake', KEY, 'x']), payload={'text': 'I am a person'})
    _person(db, epoch, 'real person')
    assert _drain(db, epoch, running) == ['real person', 'I am a person']


def test_person_arriving_between_preclaim_read_and_write_is_handled_without_livelock(store):
    db, epoch, running = store
    settle_session_input(db, epoch=epoch, admission_id=running['admission_id'], generation=running['generation'],
                         outcome='completed')
    wake = _wake(db, epoch, 1)
    _wake(db, epoch, 2)
    # The caller validated the wake as head; a person commits before its claim write runs.
    _person(db, epoch, 'hello')
    assert claim_session_input(db, epoch=epoch, session_id='s', head=wake['admission_id']) is False
    from hermes_state_runtime import list_session_admissions, select_queue_head
    head = select_queue_head([r for r in list_session_admissions(db, session_id='s') if r['status'] == 'queued'])
    assert head['payload']['text'] == 'hello'
    claimed = claim_session_input(db, epoch=epoch, session_id='s', head=head['admission_id'])
    assert claimed['payload']['text'] == 'hello'
    assert _drain(db, epoch, claimed) == ['wake1', 'wake2']


def test_cancelled_queued_person_leaves_the_wakes_in_order(store):
    db, epoch, running = store
    _wake(db, epoch, 1), _wake(db, epoch, 2)
    person = _person(db, epoch, 'hello')
    cancel_session_input(db, epoch=epoch, admission_id=person['admission_id'])
    assert _drain(db, epoch, running) == ['wake1', 'wake2']


def test_cancelled_wake_is_not_run_and_the_person_still_goes_first(store):
    db, epoch, running = store
    first = _wake(db, epoch, 1)
    _wake(db, epoch, 2)
    _person(db, epoch, 'hello')
    cancel_session_input(db, epoch=epoch, admission_id=first['admission_id'])
    assert _drain(db, epoch, running) == ['hello', 'wake2']


def test_restart_with_a_mixed_queue_keeps_the_rule_and_loses_no_wake(tmp_path):
    path = tmp_path / 'state.db'
    db = SessionDB(path)
    db.create_session('s', source='telegram')
    epoch = begin_runtime_epoch(db, instance_id='first')
    _wake(db, epoch, 1), _wake(db, epoch, 2)
    _person(db, epoch, 'hello')
    db.close()
    db = SessionDB(path)
    try:
        epoch = begin_runtime_epoch(db, instance_id='restart')
        recover_session_inputs(db, epoch=epoch)
        order = []
        while row := claim_session_input(db, epoch=epoch, session_id='s'):
            order.append(row['payload']['text'])
            settle_session_input(db, epoch=epoch, admission_id=row['admission_id'], generation=row['generation'],
                                 outcome='completed')
        assert order == ['hello', 'wake1', 'wake2']
    finally:
        db.close()


@pytest.mark.asyncio
async def test_authority_drain_runs_the_person_before_queued_kanban_wakes(monkeypatch):
    """Real runner, adapter, authority and drain: wake, wake and a person queued behind a running turn."""
    from gateway.config import GatewayConfig, Platform, PlatformConfig
    from gateway.platforms.base import SendResult
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from gateway.session_results import execution_result
    from gateway.wake import deliver_wake
    from hermes_state_runtime import list_session_admissions
    from plugins.platforms.discord.adapter import DiscordAdapter

    monkeypatch.setenv('DISCORD_ALLOWED_USERS', '42')
    runner = GatewayRunner(GatewayConfig())
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token='fixture-token', typing_indicator=False))

    async def send(chat_id, content, reply_to=None, metadata=None):
        return SendResult(success=True, message_id='sent')
    monkeypatch.setattr(adapter, 'send', send)
    adapter.gateway_runner = runner
    runner.adapters = {Platform.DISCORD: adapter}
    authority = await initialize_session_authority(runner, profile_id='default', instance_id='owner')
    runner._wire_adapter_handlers(adapter)
    source = adapter.build_source(chat_id='42', chat_type='dm', user_id='42')
    key = runner.session_store._generate_session_key(source)
    release = asyncio.Event()
    started = []

    async def turn(event, source, quick_key, run_generation):
        started.append(event.text)
        if event.text == 'A':
            await release.wait()
        captured = execution_result.get()
        if captured is not None:
            captured['result'] = {'final_response': 'ok', 'messages': []}
        return 'ok'
    monkeypatch.setattr(runner, '_handle_message_with_agent', turn)

    await adapter.handle_message(MessageEvent(text='A', source=source, message_id='A'))
    await async_wait_until(lambda: started == ['A'], what='A to hold the turn')
    await deliver_wake(adapter, text='[kanban] wake one', source=source)
    await deliver_wake(adapter, text='[kanban] wake two', source=source)
    await adapter.handle_message(MessageEvent(text='[kanban] B typed by a person', source=source, message_id='B'))
    sid = runner.session_store.peek_session_id(key)
    await async_wait_until(lambda: len(list_session_admissions(authority.db, session_id=sid)) >= 4,
                           what='both wakes and B queued behind A')
    release.set()
    await async_wait_until(lambda: len(started) == 4, timeout=20, what='every queued row to run exactly once')
    assert started == ['A', '[kanban] B typed by a person', '[kanban] wake one', '[kanban] wake two']
