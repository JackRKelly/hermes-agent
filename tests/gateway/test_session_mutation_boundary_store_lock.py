"""A committed reset, compress or branch projects while a worker holds ``SessionStore._lock``.

The receipt is committed before the projection runs on the loop. A 5 s ``LoopLockTimeout`` there
would leave the route on the old session and drop ``session.updated``, so the projection takes the
store lock in a worker thread. The loop-affine state (``authority.sessions``, ``adapter.policies``,
the source registry, the agent eviction) must still change ON the loop: a worker changing a dict
the loop iterates raises ``RuntimeError`` on either side.

These run the REAL ``restore_local_session`` over a real authority and state.db.
"""
import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from gateway import holder_lock
from gateway.session_contract import SessionRef
from tests.gateway.test_holder_lock import _start_holder
from tests.waiting import async_wait_until


class _ThreadSet(set):
    """A set that records which thread added to or discarded from it."""

    def __init__(self, data, name, log):
        super().__init__(data)
        self._name, self._log = name, log

    def add(self, item):
        self._log.append((self._name, threading.get_ident()))
        super().add(item)

    def discard(self, item):
        self._log.append((self._name, threading.get_ident()))
        super().discard(item)


class _ThreadLog(dict):
    """A dict that records which thread wrote to it."""

    def __init__(self, data, name, log):
        super().__init__(data)
        self._name, self._log = name, log

    def __setitem__(self, key, value):
        self._log.append((self._name, threading.get_ident()))
        super().__setitem__(key, value)


async def _authority(tmp_path, monkeypatch):
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_controls import AuthorityConnection
    from gateway.session_local import create_local_session
    from gateway.session_local_recovery import restore_local_session

    monkeypatch.setattr(run, "_load_gateway_config", lambda: {"platform_toolsets": {"cli": []}})
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    runner = SimpleNamespace(session_store=store, _session_db=store._db, adapters={}, _draining=False,
                             _cached_agent_for=lambda route: None)
    runner._adapter_for_source = lambda source: runner.adapters.get(source.platform)
    authority = await initialize_session_authority(runner, profile_id=str(tmp_path / "fixture"), instance_id="owner")
    viewer = AuthorityConnection(authority, object(), {"user_id": "human", "profile_id": str(tmp_path / "fixture")})
    ref = create_local_session(authority, viewer.actor, {"request_id": "r", "source": "cli",
                                                         "cwd": str(tmp_path), "model": "m", "toolsets": []})
    restore_local_session(authority, ref.session_id)
    return authority, store, ref


def _record(monkeypatch, authority, ref, order, writes):
    """Log every step with its thread: the plan's store step and apply, the eviction, the entry
    publish and the ``session.updated`` event; log every in-memory write with its thread."""
    import gateway.session_local_recovery as recovery
    import gateway.session_mutations as mutations
    real_plan, real_publish = recovery.plan_local_restore, mutations._publish_boundary_entry

    def plan(auth, sid):
        order.append(("plan", threading.get_ident()))  # the plan reads ``authority.sessions``: loop only
        inner = real_plan(auth, sid)
        step, apply = inner.store_step, inner.apply

        def logged_step():
            order.append(("store_step", threading.get_ident()))
            return step()

        def logged_apply():
            order.append(("apply", threading.get_ident()))
            return apply()
        inner.store_step = logged_step if step is not None else None
        inner.apply = logged_apply
        return inner

    def publish(*args):
        order.append(("publish_entry", threading.get_ident()))
        return real_publish(*args)

    monkeypatch.setattr(recovery, "plan_local_restore", plan)
    monkeypatch.setattr(mutations, "_publish_boundary_entry", publish)
    authority.runner._evict_cached_agent = lambda route: order.append(("evict", threading.get_ident()))
    authority.sessions = _ThreadLog(authority.sessions, "sessions", writes)
    authority.retired_local = _ThreadSet(authority.retired_local, "retired_local", writes)
    adapter = recovery.local_adapter(authority)
    adapter.policies = _ThreadLog(adapter.policies, "policies", writes)
    real_register = adapter.register_source
    monkeypatch.setattr(adapter, "register_source",
                        lambda source: (writes.append(("register_source", threading.get_ident())),
                                        real_register(source))[1])
    live = authority.sessions.get(ref.session_id)
    if live is not None:
        real_event = live.event_stream.publish
        monkeypatch.setattr(live.event_stream, "publish",
                            lambda *a, **kw: (order.append((kw.get("event_type", "event"), threading.get_ident())),
                                              real_event(*a, **kw))[1])


async def _while_held(store, monkeypatch, projection_factory):
    """Run the projection while a thread holds the store lock past the loop's limit."""
    monkeypatch.setattr(holder_lock, "LOOP_WAIT_LIMIT_S", 0.3)
    thread, release = _start_holder(store._lock)
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0)
    tick_task = asyncio.ensure_future(ticker())
    projection = asyncio.ensure_future(projection_factory())
    try:
        started = time.monotonic()
        # Longer than the 0.3 s on-loop limit: a loop-side lock take would have raised by now.
        await async_wait_until(lambda: ticks >= 10 and time.monotonic() - started > 0.5,
                               what="past the on-loop limit with the loop still ticking")
        assert not projection.done()
        release.set()
        await asyncio.wait_for(projection, 10)
    finally:
        release.set()
        tick_task.cancel()
        thread.join(10)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["reset", "compress"])
async def test_a_live_boundary_restores_off_loop_and_applies_on_the_loop(tmp_path, monkeypatch, operation):
    from gateway.session_mutations import _project_result
    authority, store, ref = await _authority(tmp_path, monkeypatch)
    live = authority.sessions[ref.session_id]
    route = live.route
    with store._lock:
        store._entries.pop(route)  # the route the restore must rebuild under the lock
    order, writes, loop_thread = [], [], threading.get_ident()
    _record(monkeypatch, authority, ref, order, writes)
    generation = authority.db.get_session(ref.session_id)["runtime_generation"]

    await _while_held(store, monkeypatch, lambda: _project_result(
        authority, SessionRef(authority.profile_id, ref.session_id), live,
        {"operation": operation, "expected_generation": generation}, {"execution_generation": generation},
        None, applied=True))

    # Restore (lock step in a worker, apply on the loop), the eviction, the entry publish, and only
    # then the event: a subscriber never sees ``session.updated`` before the route moved.
    assert [name for name, _ in order] == ["plan", "store_step", "apply", "evict", "publish_entry", "session.updated"]
    threads = dict(order)
    assert threads["store_step"] != loop_thread and threads["publish_entry"] != loop_thread
    assert threads["plan"] == loop_thread  # off the loop it would iterate ``authority.sessions`` under the loop
    assert threads["apply"] == threads["evict"] == threads["session.updated"] == loop_thread
    assert {thread for _, thread in writes} <= {loop_thread}
    with store._lock:
        assert route in store._entries


@pytest.mark.asyncio
async def test_a_cold_branch_restores_off_loop_and_changes_loop_state_on_the_loop(tmp_path, monkeypatch):
    from gateway.session_mutations import _project_session_boundary
    authority, store, ref = await _authority(tmp_path, monkeypatch)
    authority.sessions.pop(ref.session_id)  # cold: the branch's session is not in memory yet
    order, writes, loop_thread = [], [], threading.get_ident()
    _record(monkeypatch, authority, ref, order, writes)

    await _while_held(store, monkeypatch, lambda: _project_session_boundary(
        authority, SessionRef(authority.profile_id, "parent"), "branch", {"branched_session_id": ref.session_id}))

    assert [name for name, _ in order] == ["plan", "store_step", "apply"]
    assert dict(order)["store_step"] != loop_thread and dict(order)["plan"] == loop_thread
    # Every in-memory change landed, each one on the loop thread.
    assert {name for name, _ in writes} == {"sessions", "retired_local", "policies", "register_source"}
    assert {thread for _, thread in writes} == {loop_thread}
    assert ref.session_id in authority.sessions


@pytest.mark.asyncio
@pytest.mark.parametrize("cold", [True, False])
async def test_a_refused_restore_surfaces_and_leaves_nothing_half_applied(tmp_path, monkeypatch, cold):
    import gateway.session_local_recovery as recovery
    from gateway.session_mutations import _project_session_boundary
    from hermes_state_runtime import RuntimeStoreError

    authority, store, ref = await _authority(tmp_path, monkeypatch)
    route = authority.sessions[ref.session_id].route
    if cold:
        authority.sessions.pop(ref.session_id)
    with store._lock:  # the route names another session that has history: not provably a stray
        store._entries[route] = SimpleNamespace(session_id="someone-else", yolo=None)
    monkeypatch.setattr(recovery, "_stray_route_target", lambda *_a: False)
    before = dict(authority.sessions)

    with pytest.raises(RuntimeStoreError) as raised:
        await _project_session_boundary(authority, SessionRef(authority.profile_id, ref.session_id), "reset", {})

    assert raised.value.reason == "admission_conflict"
    assert dict(authority.sessions) == before  # no live session adopted, none dropped
    assert not store._lock.locked()


@pytest.mark.asyncio
async def test_a_branch_with_an_adoptable_compression_schedules_it_instead_of_committing_inline(
        tmp_path, monkeypatch):
    """The plan runs on the loop, so a due compression catch-up goes to a tracked worker and this
    restore is refused for now (``_CatchUpPending``). Planned off the loop it would commit inline."""
    import hermes_state_local_lineage
    import gateway.session_local_adoption as adoption
    from gateway.session_local_recovery import _CatchUpPending
    from gateway.session_mutations import _project_session_boundary

    authority, store, ref = await _authority(tmp_path, monkeypatch)
    authority.sessions.pop(ref.session_id)
    scheduled, inline = [], []
    monkeypatch.setattr(hermes_state_local_lineage, "adoptable_compression", lambda conn, receipt: object())
    monkeypatch.setattr(hermes_state_local_lineage, "adopt_untracked_compression",
                        lambda *a, **kw: inline.append(threading.get_ident()))
    monkeypatch.setattr(adoption, "schedule_adoption",
                        lambda auth, sid, receipt: scheduled.append((sid, threading.get_ident())))

    with pytest.raises(_CatchUpPending):
        await _project_session_boundary(authority, SessionRef(authority.profile_id, "parent"), "branch",
                                        {"branched_session_id": ref.session_id})

    assert scheduled == [(ref.session_id, threading.get_ident())]
    assert inline == []
    assert ref.session_id not in authority.sessions
