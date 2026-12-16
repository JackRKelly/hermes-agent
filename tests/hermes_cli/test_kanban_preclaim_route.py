"""``kanban_pre_claim_route``: the dispatcher routes a card's model before claiming it (both lanes)."""
from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_preclaim as pre
from hermes_cli import kanban_override_policy as pol

CLAUDE = "claude-subscription-directsdk-experimental"
ROUTE = {"provider": "openai-codex", "model": "gpt-6.3-astra", "reason": "small PR"}
CLAUDE_ROUTE = {"provider": CLAUDE, "model": "opus", "reason": "complex PR"}
POLICY_CLAUDE_ONLY = f"kanban:\n  override_policy:\n    allowed_providers: [{CLAUDE}]\n"


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / ".hermes"
    h.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(h))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    pol._logged_malformed.clear()
    kb.init_db()
    (h / "config.yaml").write_text("kanban:\n  review_dispatch: true\n")
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name: True)
    return h


class Router:
    """Stand-in for the plugin hook: records every call and answers from ``reply``."""

    def __init__(self, monkeypatch, reply=None, *, present=True, side_effect=None):
        self.calls: list[dict] = []
        self.reply, self.side_effect = reply, side_effect
        from hermes_cli import lifecycle

        monkeypatch.setattr(lifecycle, "has_hook", lambda name: present and name == pre.HOOK_NAME)
        monkeypatch.setattr(lifecycle, "invoke_hook", self._invoke)

    def _invoke(self, name, **kwargs):
        assert name == pre.HOOK_NAME
        self.calls.append(kwargs)
        if self.side_effect:
            return self.side_effect(len(self.calls), kwargs)
        return [] if self.reply is None else [self.reply]


def _spawn(seen):
    return lambda task, workspace: seen.append((task.id, task.provider_override, task.model_override)) or None


def _ready(conn, **kw):
    return kb.create_task(conn, title="card", assignee="builder", **kw)


def _in_review(conn):
    tid = _ready(conn)
    assert kb.claim_task(conn, tid, claimer="builder:1")
    assert kb.request_review(conn, tid, summary="done", reviewer="reviewer")
    assert kb.get_task(conn, tid).status == "review"
    return tid


def _kinds(conn, tid, kind):
    return [e for e in kb.list_events(conn, tid) if e.kind == kind]


def test_hook_absent_claims_exactly_as_before(home, monkeypatch):
    router = Router(monkeypatch, ROUTE, present=False)
    seen = []
    with kbc.connect() as conn:
        tid = _ready(conn)
        kbd.dispatch_once(conn, spawn_fn=_spawn(seen))
        assert _kinds(conn, tid, "preclaim_routed") == []
    assert seen == [(tid, None, None)] and router.calls == []


def test_ready_lane_route_is_on_the_row_the_worker_spawns_from(home, monkeypatch):
    router = Router(monkeypatch, ROUTE)
    seen = []
    with kbc.connect() as conn:
        tid = _ready(conn)
        kbd.dispatch_once(conn, spawn_fn=_spawn(seen))
        (event,) = _kinds(conn, tid, "preclaim_routed")
    assert seen == [(tid, "openai-codex", "gpt-6.3-astra")]
    assert event.payload["lane"] == "ready" and event.payload["reason"] == "small PR"
    (call,) = router.calls
    assert call["lane"] == "ready" and call["task_id"] == tid and call["assignee"] == "builder"
    assert call["task"]["title"] == "card" and call["task"]["status"] == "ready"


def test_review_lane_route(home, monkeypatch):
    router = Router(monkeypatch, CLAUDE_ROUTE)
    seen = []
    with kbc.connect() as conn:
        tid = _in_review(conn)
        router.calls.clear()
        kbd.dispatch_once(conn, spawn_fn=_spawn(seen))
        assert _kinds(conn, tid, "preclaim_routed")[0].payload["lane"] == "review"
    assert seen == [(tid, CLAUDE, "opus")]
    assert [c["lane"] for c in router.calls] == ["review"]


@pytest.mark.parametrize("reply", [None, {"provider": "x"}, {"model": "m"}, {"provider": " ", "model": "m"}, "nope"])
def test_none_or_malformed_route_claims_unrouted(home, monkeypatch, reply):
    Router(monkeypatch, reply)
    seen = []
    with kbc.connect() as conn:
        tid = _ready(conn)
        kbd.dispatch_once(conn, spawn_fn=_spawn(seen))
        assert _kinds(conn, tid, "preclaim_routed") == []
    assert seen == [(tid, None, None)]


def test_raising_hook_never_blocks_the_claim(home, monkeypatch):
    def boom(_n, _kw):
        raise RuntimeError("router down")

    router = Router(monkeypatch, side_effect=boom)
    seen = []
    with kbc.connect() as conn:
        tid = _ready(conn)
        kbd.dispatch_once(conn, spawn_fn=_spawn(seen))
        assert kb.get_task(conn, tid).status == "running"
    assert seen == [(tid, None, None)] and len(router.calls) == 1


def test_route_the_override_policy_refuses_is_not_applied(home, monkeypatch):
    (home / "config.yaml").write_text(POLICY_CLAUDE_ONLY)
    Router(monkeypatch, ROUTE)  # non-Claude route for an assignee with no per_assignee pair
    seen = []
    with kbc.connect() as conn:
        tid = _ready(conn)
        kbd.dispatch_once(conn, spawn_fn=_spawn(seen))
        assert _kinds(conn, tid, "preclaim_routed") == []
    assert seen == [(tid, None, None)]


def test_override_backstop_still_strips_a_refused_pin_before_routing(home, monkeypatch):
    (home / "config.yaml").write_text(POLICY_CLAUDE_ONLY)
    router = Router(monkeypatch, CLAUDE_ROUTE)
    seen = []
    with kbc.connect() as conn:
        tid = _ready(conn)
        conn.execute("UPDATE tasks SET model_override='gpt-6.2-astra', provider_override='openai-codex' WHERE id=?", (tid,))
        conn.commit()
        kbd.dispatch_once(conn, spawn_fn=_spawn(seen))
        assert len(_kinds(conn, tid, "model_override_refused")) == 1
    # The router saw the card after the backstop, with the refused pin already gone.
    assert router.calls[0]["task"]["model_override"] is None
    assert seen == [(tid, CLAUDE, "opus")]


def test_route_equal_to_current_override_writes_nothing(home, monkeypatch):
    Router(monkeypatch, CLAUDE_ROUTE)
    seen = []
    with kbc.connect() as conn:
        tid = _ready(conn, model_override="opus", provider_override=CLAUDE)
        kbd.dispatch_once(conn, spawn_fn=_spawn(seen))
        assert _kinds(conn, tid, "preclaim_routed") == []
    assert seen == [(tid, CLAUDE, "opus")]


def test_card_changed_between_route_and_claim_is_refused_then_rerouted(home, monkeypatch):
    """First answer is computed from a card a comment then changes; the claim-time check refuses
    it (nothing written) and the dispatcher routes again from the fresh row."""
    state = {}

    def reply(n, _kw):
        if n == 1:
            with kbc.connect() as other:  # another writer touches the card mid-route
                kb.add_comment(other, state["tid"], "human", "bigger than it looked")
            return [{"provider": "openai-codex", "model": "stale-model", "reason": "first"}]
        return [CLAUDE_ROUTE]

    router = Router(monkeypatch, side_effect=reply)
    seen = []
    with kbc.connect() as conn:
        tid = state["tid"] = _ready(conn)
        kbd.dispatch_once(conn, spawn_fn=_spawn(seen))
        routed = _kinds(conn, tid, "preclaim_routed")
    assert len(router.calls) == 2 and [e.payload["model"] for e in routed] == ["opus"]
    assert seen == [(tid, CLAUDE, "opus")]


def test_card_that_keeps_changing_fails_open_to_an_unrouted_claim(home, monkeypatch):
    state = {}

    def churn(_n, _kw):
        with kbc.connect() as other:
            kb.add_comment(other, state["tid"], "human", "again")
        return [ROUTE]

    router = Router(monkeypatch, side_effect=churn)
    seen = []
    with kbc.connect() as conn:
        tid = state["tid"] = _ready(conn)
        kbd.dispatch_once(conn, spawn_fn=_spawn(seen))
        assert _kinds(conn, tid, "preclaim_routed") == []
        assert kb.get_task(conn, tid).status == "running"
    assert len(router.calls) == pre._MAX_ROUTE_ATTEMPTS and seen == [(tid, None, None)]


def test_route_is_refused_for_a_card_claimed_in_the_meantime(home, monkeypatch):
    Router(monkeypatch, ROUTE)
    with kbc.connect() as conn:
        tid = _ready(conn)
        apply = pre.compute_route(conn, tid, "ready", "builder")
        assert apply is not None
        assert kb.claim_task(conn, tid, claimer="other:1")
        with pytest.raises(pre.RouteStale):
            apply(conn)
        assert kb.get_task(conn, tid).model_override is None


def test_claim_without_before_claim_is_unchanged(home):
    with kbc.connect() as conn:
        tid = _ready(conn)
        assert kb.claim_task(conn, tid, claimer="builder:1").status == "running"
