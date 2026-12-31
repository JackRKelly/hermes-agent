"""``worker_claim_origin`` remembers what it already read per database and execution.

A managed turn holds thousands of receipts and the claim is recomputed on every request; each row read
is a wait for the GIL on the gateway loop. Receipts are append-only per execution, so a found origin
never changes and a checked sequence never starts matching: a repeat call reads only newer receipts.
"""
import json
from contextlib import contextmanager

import pytest

import hermes_state_worker_compression as wc
from hermes_state import SessionDB

PLAIN = json.dumps({'value': None})


def assignment(parent, child='c1'):
    return json.dumps({'value': None, 'worker_assignment': {'parent': parent, 'session_id': child}})


def make_db(path):
    db = SessionDB(db_path=path)
    db.create_session('s0', source='test')

    def seed(conn):
        conn.execute("INSERT INTO worker_executions(execution_id,session_id,kind,owner_epoch,generation,status,"
                     "adoption_digest) VALUES('e1','s0','compute',1,1,'running','d')")
    db._execute_write(seed)
    return db


def add(db, sequence, result, execution='e1'):
    def write(conn):
        conn.execute('INSERT INTO worker_receipts(execution_id,sequence,payload_digest,result_json) VALUES(?,?,?,?)',
                     (execution, sequence, f'd{sequence}', result))
    db._execute_write(write)


def claim(db, execution='e1', session='s-now'):
    return wc.worker_claim_origin(db, {'execution_id': execution, 'session_id': session})


def uncached(db, execution='e1', session='s-now'):
    """The query the function ran before the cache."""
    with db._read_ctx() as conn:
        row = conn.execute("SELECT result_json FROM worker_receipts WHERE execution_id=? "
                           "AND json_extract(result_json,'$.worker_assignment.parent') IS NOT NULL ORDER BY sequence LIMIT 1",
                           (execution,)).fetchone()
    return json.loads(row[0])['worker_assignment']['parent'] if row else session


@pytest.fixture
def db(tmp_path):
    db = make_db(tmp_path / 'a.db')
    yield db
    db.close()


@pytest.fixture
def sequences_read(monkeypatch):
    """The receipt rows each read hands to Python, counted through the connection."""
    seen = []
    from hermes_state import SessionDB as DB
    real = DB._read_ctx

    @contextmanager
    def counting(self, *a, **k):
        with real(self, *a, **k) as conn:
            yield _Spy(conn, seen)

    monkeypatch.setattr(DB, '_read_ctx', counting)
    return seen


class _Spy:
    def __init__(self, conn, seen):
        self._conn, self._seen = conn, seen

    def execute(self, sql, args=()):
        cursor = self._conn.execute(sql, args)
        if 'result_json' in sql and 'worker_receipts' in sql:
            self._seen.append((sql, args))
        return cursor


def test_not_found_answers_the_current_session_and_matches_the_uncached_query(db):
    for i in range(1, 6):
        add(db, i, PLAIN)
    assert claim(db) == uncached(db) == 's-now'


def test_found_origin_is_the_first_publication_by_sequence_and_is_remembered(db, sequences_read):
    add(db, 1, PLAIN)
    add(db, 2, assignment('s0', 'c1'))
    add(db, 3, assignment('c1', 'c2'))  # a later rotation never replaces the original identity
    assert claim(db) == uncached(db) == 's0'
    reads = len(sequences_read)
    assert claim(db) == 's0'
    assert len(sequences_read) == reads  # served from memory, no read


def test_not_found_then_found_after_a_later_receipt(db):
    add(db, 1, PLAIN)
    assert claim(db) == 's-now'
    add(db, 2, PLAIN)
    assert claim(db) == 's-now'
    add(db, 3, assignment('s0'))
    assert claim(db) == uncached(db) == 's0'


def test_a_repeat_call_reads_only_receipts_newer_than_the_last_check(db, sequences_read):
    for i in range(1, 4):
        add(db, i, PLAIN)
    claim(db)
    sequences_read.clear()
    claim(db)
    after_args = [args for _, args in sequences_read if len(args) == 3]
    assert after_args and all(a[1] == 3 for a in after_args)  # sequence > 3 only


def test_a_receipt_landing_between_checks_is_never_skipped(db):
    add(db, 1, PLAIN)
    claim(db)
    add(db, 2, assignment('s0'))
    add(db, 3, PLAIN)
    assert claim(db) == 's0'


def test_two_databases_with_the_same_execution_id_do_not_share_answers(tmp_path):
    one, two = make_db(tmp_path / 'one.db'), make_db(tmp_path / 'two.db')
    try:
        add(one, 1, assignment('s0'))
        add(two, 1, PLAIN)
        assert claim(one) == 's0'
        assert claim(two) == 's-now'
        add(two, 2, assignment('s0-other'))
        assert claim(two) == 's0-other'
        assert claim(one) == 's0'
    finally:
        one.close()
        two.close()


def test_origin_survives_a_session_rotation_of_the_execution(db):
    add(db, 1, assignment('s0', 'c1'))
    db.create_session('c1', source='test')
    assert claim(db, session='s0') == 's0'
    db._execute_write(lambda conn: conn.execute("UPDATE worker_executions SET session_id='c1' WHERE execution_id='e1'"))
    assert claim(db, session='c1') == 's0' == uncached(db, session='c1')


def test_compaction_of_read_results_does_not_change_the_answer(db):
    add(db, 1, json.dumps({'messages': ['x']}))
    add(db, 2, assignment('s0'))
    assert claim(db) == 's0'
    db._execute_write(lambda conn: conn.execute(
        "UPDATE worker_receipts SET result_json='{\"retired\": true}' WHERE sequence=1"))
    assert claim(db) == uncached(db) == 's0'


def test_the_memory_is_bounded(db, monkeypatch):
    monkeypatch.setattr(wc, '_ORIGIN_CACHE_MAX', 3)
    add(db, 1, assignment('s0'))
    for i in range(10):
        claim(db, execution=f'none{i}')
    assert len(wc._origin_caches[db]) == 3
    assert claim(db) == 's0'  # an evicted entry is recomputed, never wrong
