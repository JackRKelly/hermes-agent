"""``session.prune`` bookkeeping (shared route fence, ``sessions.json`` strip) stays off the loop.

After each prune RPC the owner fenced the deleted ids' routes in the shared index and rewrote the
``sessions.json`` mirror, synchronously on the gateway loop (seconds per call on a 50k-route
install). The blocking half now runs in a worker thread; the loop-affine release stays on the loop.
"""
import asyncio
import json
import os
import stat
import threading
from types import SimpleNamespace

import pytest

from gateway import session_mutations
from gateway.config import GatewayConfig
from gateway.session import SessionStore
from gateway.session_mirror_strip import stripped_chunks
from hermes_state import SessionDB
from hermes_state_mutation_retirement import retire_routes, route_retired
from utils import atomic_json_write


def _quiet_release(monkeypatch):
    for target in ('gateway.session_policy.release_launch_secrets',
                   'gateway.session_policy.release_session_workspaces',
                   'gateway.session_local_mcp.release_editor_mcp',
                   'gateway.session_worker_construct.release_session_prefill'):
        monkeypatch.setattr(target, lambda *a, **k: None)


def test_blocking_store_work_runs_in_a_worker_thread_after_the_loop_release(monkeypatch):
    _quiet_release(monkeypatch)
    calls = []
    loop_thread = {}

    def note(name):
        calls.append((name, threading.get_ident() == loop_thread['id']))

    store = SimpleNamespace(
        retire_runtime_sessions=lambda ids: note('retire_runtime'),
        fence_retired_routes=lambda ids, **kw: note('fence'),
        strip_retired_mirror_routes=lambda ids: note('strip'),
        _routing_db=SimpleNamespace(db_path='/launch/state.db'))
    authority = SimpleNamespace(runner=SimpleNamespace(session_store=store), profile_id='p',
                                db=SimpleNamespace(db_path='/secondary/state.db'), sessions={})
    monkeypatch.setattr('hermes_state_mutation_retirement.expiring_retirements', lambda db, ids: set())
    monkeypatch.setattr(session_mutations, '_release_live_sessions', lambda a, ids: note('release'))

    async def run():
        loop_thread['id'] = threading.get_ident()
        await session_mutations.retire_live_sessions_off_loop(authority, ['gone'])

    asyncio.run(run())
    # In-memory retirement and the loop-affine release first, then the fence, then the strip
    # ("strip after the fences"); only the two blocking store calls leave the loop thread.
    assert calls == [('retire_runtime', True), ('release', True), ('fence', False), ('strip', False)]


def test_a_failed_fence_is_logged_and_the_strip_still_runs(monkeypatch):
    _quiet_release(monkeypatch)
    stripped = []

    def broken(ids, **_):
        raise OSError('disk gone')
    store = SimpleNamespace(retire_runtime_sessions=lambda ids: None, fence_retired_routes=broken,
                            strip_retired_mirror_routes=stripped.append,
                            _routing_db=SimpleNamespace(db_path='/launch/state.db'))
    authority = SimpleNamespace(runner=SimpleNamespace(session_store=store), profile_id='p',
                                db=SimpleNamespace(db_path='/secondary/state.db'), sessions={})
    monkeypatch.setattr('hermes_state_mutation_retirement.expiring_retirements', lambda db, ids: set())
    asyncio.run(session_mutations.retire_live_sessions_off_loop(authority, ['gone']))  # does not raise
    assert stripped == [['gone']]


# -- sessions.json strip: same result as the load / filter / dump it replaced ----------------------


def _reference_strip(data, db, targets):
    """The previous ``strip_retired_mirror_routes`` body, as the oracle."""
    kept = {}
    for key, entry in data.items():
        sid = entry.get('session_id') if isinstance(entry, dict) else None
        if (key.startswith('_') or not isinstance(sid, str) or (targets is not None and sid not in targets)
                or not route_retired(db, key, json.dumps({'session_id': sid}))):
            kept[key] = entry
    return kept


@pytest.fixture
def store(tmp_path):
    with SessionDB(db_path=tmp_path / 'state.db') as db:
        store = SessionStore(tmp_path / 'sessions', GatewayConfig())
        store._db = db
        store.sessions_dir.mkdir(parents=True, exist_ok=True)
        yield store


def _mirror(entries):
    return {'_README': 'legacy ünïcode mirror', **entries}


ROUTES = {
    'agent:main:t:1': {'session_id': 'retired-a', 'origin': {'chat': 'ä\u2028"q"'}},
    'agent:main:t:2': {'session_id': 'live-b', 'n': [1, {'x': None}]},
    'agent:main:t:3': {'session_id': 'retired-c'},
    'agent:main:t:4': 'not an entry',
    'agent:main:t:5': {'no_session_id': True},
    'agent:main:t:6': {'session_id': 5},
    '_private': {'session_id': 'retired-a'},
}


@pytest.mark.parametrize('targets', [None, ['retired-a', 'live-b'], ['retired-a', 'retired-c'], ['nothing']])
def test_strip_matches_the_reference_and_only_rewrites_when_something_goes(store, targets):
    db = store._db
    db._execute_write(lambda conn: retire_routes(conn, ['retired-a', 'retired-c']))
    path = store.sessions_dir / 'sessions.json'
    atomic_json_write(path, _mirror(ROUTES), mode=0o600)
    before = path.read_text(encoding='utf-8')
    inode = os.stat(path).st_ino
    expected = _reference_strip(json.loads(before), db, None if targets is None else set(targets))

    store.strip_retired_mirror_routes(targets)

    after = json.loads(path.read_text(encoding='utf-8'))
    assert after == expected and list(after) == list(expected)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    if expected == json.loads(before):  # nothing to strip: the file is not touched
        assert path.read_text(encoding='utf-8') == before and os.stat(path).st_ino == inode


def test_strip_keeps_kept_members_byte_for_byte_and_handles_all_removed(store):
    db = store._db
    db._execute_write(lambda conn: retire_routes(conn, ['retired-a', 'retired-c']))
    path = store.sessions_dir / 'sessions.json'
    only_retired = {k: v for k, v in ROUTES.items() if isinstance(v, dict) and v.get('session_id') in ('retired-a', 'retired-c')
                    and not k.startswith('_')}
    atomic_json_write(path, only_retired, mode=0o600)
    store.strip_retired_mirror_routes(['retired-a', 'retired-c'])
    assert json.loads(path.read_text()) == {}

    atomic_json_write(path, _mirror(ROUTES), mode=0o600)
    store.strip_retired_mirror_routes(['retired-a', 'retired-c'])
    out = path.read_text(encoding='utf-8')
    # Nothing was re-encoded: the surviving members are the input's own text, same indent and escapes.
    expected = {k: v for k, v in ROUTES.items() if not (isinstance(v, dict) and v.get('session_id') in ('retired-a', 'retired-c')
                                                         and not k.startswith('_'))}
    assert out == json.dumps(_mirror(expected), indent=2, ensure_ascii=False)


def test_stripped_chunks_follows_json_load_for_malformed_and_duplicate_input():
    never = lambda key, sid: False  # noqa: E731
    for bad in ('', '[1]', '{"a": 1', '{"a": 1,}', '{"a" 1}', '{} trailing', '{1: 2}'):
        with pytest.raises(ValueError):
            stripped_chunks(bad, never, None)
    assert stripped_chunks('{}', lambda k, s: True, None) is None
    # json.load keeps the last duplicate at the first position; so does the strip.
    text = '{"a": {"session_id": "x"}, "b": 1, "a": {"session_id": "y"}}'
    out = ''.join(stripped_chunks(text, lambda key, sid: sid == 'x', None) or ['unchanged'])
    assert out == 'unchanged'
    out = ''.join(stripped_chunks(text, lambda key, sid: sid == 'y', None))
    assert json.loads(out) == {'b': 1}


def test_a_large_mirror_is_stripped_in_chunks(store):
    db = store._db
    ids = [f'old-{i}' for i in range(2400)]  # more kept and stripped members than one write chunk
    db._execute_write(lambda conn: retire_routes(conn, ids))
    routes = {f'agent:main:t:{i}': {'session_id': (ids[i] if i % 2 else f'live-{i}')} for i in range(2400)}
    path = store.sessions_dir / 'sessions.json'
    atomic_json_write(path, routes, mode=0o600)
    store.strip_retired_mirror_routes(ids)
    assert json.loads(path.read_text()) == {k: v for k, v in routes.items() if v['session_id'].startswith('live-')}
