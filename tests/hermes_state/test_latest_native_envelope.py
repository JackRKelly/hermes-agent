"""``latest_native_envelope`` answers what the full-history scan of ``list_session_admissions`` did.

A route wake used to read and parse every admission of the chat on the event loop to find the newest
``native_text_v1``; the reader must keep that scan's exact answer (any status, newest key row decides,
a JSON null still decides) while touching one row.
"""
import sqlite3

import pytest

import hermes_state_runtime as rt
from hermes_state import SessionDB

ENVELOPE = {'provenance': {'platform': 'telegram'}, 'route': 'agent:main:telegram:dm:1'}


@pytest.fixture
def store(tmp_path):
    db = SessionDB(db_path=tmp_path / 'state.db')
    db.create_session('chat', source='test')
    db.create_session('other', source='test')
    epoch = rt.begin_runtime_epoch(db, instance_id='boot')
    counter = iter(range(10_000))

    def admit(payload, *, session='chat', status=None):
        row = rt.admit_session_input(db, epoch=epoch, principal_id='human', session_id=session,
                                     request_id=f'r{next(counter)}', payload=payload)
        if status is not None:
            db._conn.execute('UPDATE session_admissions SET status=? WHERE admission_id=?', (status, row['admission_id']))
            db._conn.commit()
    yield db, admit
    db.close()


def scan(db, session_id):
    """The code ``committed_route_envelope`` ran before the dedicated reader: the whole history, parsed."""
    prior = rt.list_session_admissions(db, session_id=session_id, pending_only=False)
    return next((r['payload']['native_text_v1'] for r in reversed(prior) if 'native_text_v1' in r['payload']), None)


def assert_same(db, session_id, expected):
    assert rt.latest_native_envelope(db, session_id=session_id) == scan(db, session_id) == expected


def test_no_rows(store):
    db, _ = store
    assert_same(db, 'chat', None)


def test_rows_without_the_key(store):
    db, admit = store
    admit({'text': 'a'})
    admit({'local_automation_v1': {'identity': 'x'}})
    assert_same(db, 'chat', None)


def test_newest_key_row_wins_and_is_not_always_the_newest_row(store):
    db, admit = store
    admit({'text': 'a', 'native_text_v1': {'provenance': {}, 'n': 1}})
    admit({'text': 'b', 'native_text_v1': ENVELOPE})
    admit({'text': 'newest row has no key'})
    assert_same(db, 'chat', ENVELOPE)


def test_newest_key_row_without_provenance_is_not_replaced_by_an_older_one(store):
    db, admit = store
    admit({'native_text_v1': ENVELOPE})
    admit({'native_text_v1': {'route': 'no provenance'}})
    assert_same(db, 'chat', {'route': 'no provenance'})


def test_newest_key_holding_json_null_decides_and_yields_none(store):
    db, admit = store
    admit({'native_text_v1': ENVELOPE})
    admit({'native_text_v1': None})
    assert_same(db, 'chat', None)


def test_every_status_counts(store):
    db, admit = store
    admit({'native_text_v1': {'provenance': {}, 'n': 'old'}}, status='terminal')
    admit({'native_text_v1': {'provenance': {}, 'n': 'unknown'}}, status='unknown')
    admit({'native_text_v1': ENVELOPE}, status='terminal')
    assert_same(db, 'chat', ENVELOPE)


def test_other_chats_are_not_read(store):
    db, admit = store
    admit({'native_text_v1': ENVELOPE}, session='other')
    assert_same(db, 'chat', None)
    assert_same(db, 'other', ENVELOPE)


def test_newest_first_read_is_served_by_the_target_seq_index_on_new_and_upgraded_stores(tmp_path):
    """No sort over the chat's history, so the cost does not grow with it; an older store gains the index on open."""
    path = tmp_path / 'state.db'
    with SessionDB(db_path=path):
        pass
    raw = sqlite3.connect(path)
    raw.execute('DROP INDEX IF EXISTS session_admissions_target_seq')  # a store from before the reader
    raw.commit()
    raw.close()
    with SessionDB(db_path=path) as db:
        with db._read_ctx() as conn:
            plan = ' '.join(str(r[-1]) for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT payload_json FROM session_admissions WHERE target_session_id=? "
                "AND json_type(payload_json, '$.native_text_v1') IS NOT NULL ORDER BY seq DESC LIMIT 1", ('chat',)))
    assert 'session_admissions_target_seq' in plan and 'TEMP B-TREE' not in plan, plan
