"""``list_session_admissions_matching`` / ``latest_native_payload`` keep the full scan's answers.

Callers used to read every admission of a chat on the event loop to find one row; each row handed to
Python is a chance to wait for the GIL behind a busy thread. The new readers must return a superset
the caller's own test narrows to the SAME rows (same order, so the same winner), while handing back
at most the matching rows: counted here, not timed.
"""
import json
from contextlib import contextmanager

import pytest

import hermes_state_runtime as rt
from hermes_state import SessionDB


def ident(*parts):
    return json.dumps(list(parts), separators=(',', ':'))


A, B, C = ident('completion', 'a', 1), ident('completion', 'b', 2), ident('completion', 'c', 3)


class _Counting:
    """Counts the rows a read hands to Python."""

    def __init__(self, conn, box):
        self._conn, self._box = conn, box

    def execute(self, sql, args=()):
        cursor = self._conn.execute(sql, args)
        return _CountedCursor(cursor, self._box)


class _CountedCursor:
    def __init__(self, cursor, box):
        self._cursor, self._box = cursor, box

    def __iter__(self):
        for row in self._cursor:
            self._box.append(1)
            yield row

    def fetchone(self):
        row = self._cursor.fetchone()
        self._box.extend([1] if row is not None else [])
        return row

    def fetchall(self):
        rows = self._cursor.fetchall()
        self._box.extend([1] * len(rows))
        return rows


@pytest.fixture
def store(tmp_path):
    db = SessionDB(db_path=tmp_path / 'state.db')
    db.create_session('chat', source='test')
    db.create_session('other', source='test')
    epoch = rt.begin_runtime_epoch(db, instance_id='boot')
    n = iter(range(10_000))

    def admit(payload, *, request_id=None, session='chat', principal='human'):
        row = rt.admit_session_input(db, epoch=epoch, principal_id=principal, session_id=session,
                                     request_id=request_id or f'r{next(n)}', payload=payload)
        if request_id != 'hosted:3':  # settled at once: the queue cap counts only queued rows
            db._conn.execute("UPDATE session_admissions SET status='terminal',outcome='completed' WHERE admission_id=?",
                             (row['admission_id'],))
            db._conn.commit()
        return row

    rows = []
    for i in range(30):  # settled filler, none of it matching
        admit({'text': f'filler {i}'})
    rows.append(admit({'text': 'x', 'local_automation_v1': {'identity': A, 'owner': 'chat'}}, request_id=A))
    rows.append(admit({'text': 'y', 'native_text_v1': {'route': 'r', 'automation': {'identity': B, 'identities': [B, A, C]}}},
                      request_id=B))
    rows.append(admit({'text': 'z', 'local_automation_v1': {'identity': C, 'identities': [B]}}, request_id='dup'))
    rows.append(admit({'text': 'w', 'native_text_v1': {'route': 'r'}}, request_id='hosted:1', principal='gw'))
    rows.append(admit({'text': 'v', 'local_automation_v1': {'identity': A}}, request_id='Hosted:2'))
    rows.append(admit({'text': 'u', 'local_automation_v1': {'identity': A}}, request_id='hosted:3'))
    admit({'text': 'foreign', 'local_automation_v1': {'identity': A}}, session='other')
    yield db
    db.close()


def full(db):
    return rt.list_session_admissions(db, session_id='chat', pending_only=False)


def old_identity(rows, identity):
    return [r for r in rows
            if identity in (r['payload'].get('local_automation_v1') or r['payload'].get('native_text_v1', {}).get('automation', {}))
            .get('identities', [(r['payload'].get('local_automation_v1') or r['payload'].get('native_text_v1', {}).get('automation', {})).get('identity')])]


@pytest.mark.parametrize('identity', [A, B, C, ident('completion', 'none', 9)])
def test_identity_filter_narrows_to_the_full_scans_rows(store, identity):
    scan = old_identity(full(store), identity)
    got = rt.list_session_admissions_matching(store, session_id='chat', automation_identity=identity)
    assert old_identity(got, identity) == scan  # same rows, same order: the first is the same winner
    assert {r['admission_id'] for r in scan} <= {r['admission_id'] for r in got}
    assert len(got) < len(full(store))


def test_request_id_filter_is_exact_and_in_seq_order(store):
    assert [r['admission_id'] for r in rt.list_session_admissions_matching(store, session_id='chat', request_id='dup')] == \
        [r['admission_id'] for r in full(store) if r['request_id'] == 'dup']
    assert rt.list_session_admissions_matching(store, session_id='chat', request_id='missing') == []


def test_request_prefix_is_literal_and_case_sensitive(store):
    got = rt.list_session_admissions_matching(store, session_id='chat', request_prefix='hosted:')
    assert [r['request_id'] for r in got] == [r['request_id'] for r in full(store) if r['request_id'].startswith('hosted:')]
    assert [r['request_id'] for r in got] == ['hosted:1', 'hosted:3']


def test_filters_combine_with_and(store):
    got = rt.list_session_admissions_matching(store, session_id='chat', request_prefix='hosted:', request_id='hosted:3')
    assert [r['request_id'] for r in got] == ['hosted:3']


def test_a_filterless_call_is_refused(store):
    with pytest.raises(ValueError):
        rt.list_session_admissions_matching(store, session_id='chat')


@pytest.mark.parametrize('kwargs, most', [({'automation_identity': A}, 6), ({'request_id': 'dup'}, 1),
                                          ({'request_prefix': 'hosted:'}, 2)])
def test_new_reads_hand_python_only_the_matching_rows(store, monkeypatch, kwargs, most):
    box = []
    real = store._read_ctx

    @contextmanager
    def counting():
        with real() as conn:
            yield _Counting(conn, box)

    monkeypatch.setattr(store, '_read_ctx', counting)
    rt.list_session_admissions_matching(store, session_id='chat', **kwargs)
    assert len(box) <= most < len(full(store))


def test_latest_native_payload_is_the_newest_native_row_whole(store):
    scan = next(r['payload'] for r in reversed(full(store)) if 'native_text_v1' in r['payload'])
    assert rt.latest_native_payload(store, session_id='chat') == scan
    assert scan['text'] == 'w'
    assert rt.latest_native_payload(store, session_id='other') is None
