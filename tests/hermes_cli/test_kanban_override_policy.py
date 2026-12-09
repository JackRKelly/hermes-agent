"""Optional kanban.override_policy: Claude-only card overrides for every assignee (default off)."""
from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_override_policy as pol
from hermes_cli.kanban_db_graph import decompose_triage_task

CLAUDE = "claude-subscription-directsdk-experimental"
# Claude only for every assignee: no per_assignee pairs.
POLICY_EMPTY = f"""kanban:
  override_policy:
    allowed_providers: [{CLAUDE}]
"""
# Same, plus a config-only builder pair (the code itself exempts nobody).
POLICY = POLICY_EMPTY + """    per_assignee:
      builder: {openai-codex: gpt-6.2-astra}
"""
NON_CLAUDE = [("openai-codex", "gpt-6.2-astra"), ("antigravity-subscription-directsdk", "gemini-4-hydrogen"),
              ("venice", "some-model")]


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / ".hermes"
    h.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(h))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    pol._logged_malformed.clear()
    kb.init_db()
    return h


def _policy(home, text):
    (home / "config.yaml").write_text(text)


def _spawnable(monkeypatch):
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name: True)


def _pin(conn, tid, model="gpt-6.2-astra", provider="openai-codex"):
    """Pin a card the way a pre-policy card (or a raw writer) would, bypassing the gate."""
    conn.execute("UPDATE tasks SET model_override = ?, provider_override = ? WHERE id = ?",
                 (model, provider, tid))
    conn.commit()


def _refused(conn, tid):
    return [e for e in kb.list_events(conn, tid) if e.kind == "model_override_refused"]


def _assert_dropped(conn, tid, source):
    task = kb.get_task(conn, tid)
    assert task.model_override is None and task.provider_override is None
    ev = _refused(conn, tid)
    assert len(ev) == 1 and ev[0].payload["source"] == source
    assert ev[0].payload["provider"] == "openai-codex" and ev[0].payload["model"] == "gpt-6.2-astra"


@pytest.mark.parametrize("assignee", ["reviewer", "builder"])
@pytest.mark.parametrize("provider,model", NON_CLAUDE)
def test_non_claude_refused_at_create_set_model_and_dispatch_for_every_assignee(
    home, monkeypatch, assignee, provider, model,
):
    """per_assignee empty: the builder is refused every non-Claude provider too."""
    _spawnable(monkeypatch)
    _policy(home, POLICY_EMPTY)
    with kbc.connect() as conn:
        with pytest.raises(pol.OverrideRefused, match=f"{provider}:{model}"):
            kb.create_task(conn, title="r", assignee=assignee, model_override=model, provider_override=provider)
        tid = kb.create_task(conn, title="r", assignee=assignee)
        with pytest.raises(pol.OverrideRefused, match="allowed"):
            kb.set_model_override(conn, tid, model, provider)
        assert kb.set_model_override(conn, tid, "claude-opus", CLAUDE)
        _pin(conn, tid, model, provider)  # a pin that predates the policy
        seen = []
        kbd.dispatch_once(conn, spawn_fn=lambda t, w: seen.append((t.model_override, t.provider_override)) or None)
        assert seen == [(None, None)]
        assert len(_refused(conn, tid)) == 1


def test_per_assignee_pair_is_exact_case_insensitive_and_assignee_scoped(home):
    _policy(home, POLICY)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="b", assignee="builder",
                             model_override="GPT-6.2-Astra", provider_override="OpenAI-Codex")
        assert kb.get_task(conn, tid).model_override == "GPT-6.2-Astra"
        with pytest.raises(pol.OverrideRefused):  # wrong model
            kb.create_task(conn, title="b2", assignee="builder",
                           model_override="gpt-6-sol", provider_override="openai-codex")
        with pytest.raises(pol.OverrideRefused):  # the pair belongs to the builder only
            kb.create_task(conn, title="r", assignee="reviewer",
                           model_override="gpt-6.2-astra", provider_override="openai-codex")


def test_claude_provider_passes_for_builder(home):
    _policy(home, POLICY)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="b", assignee="builder",
                             model_override="opus", provider_override=CLAUDE)
        assert kb.get_task(conn, tid).provider_override == CLAUDE


def test_no_policy_block_changes_nothing(home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="r", assignee="reviewer",
                             model_override="gpt-6.2-astra", provider_override="openai-codex")
        assert kb.get_task(conn, tid).provider_override == "openai-codex"
    _policy(home, "kanban:\n  review_dispatch: true\n")
    assert pol.load_policy() is None


@pytest.mark.parametrize("text", [
    "kanban:\n  override_policy: nope\n",
    "kanban:\n  override_policy:\n    allowed_providers: claude\n",
    "kanban:\n  override_policy:\n    per_assignee: {builder: [x]}\n",
])
def test_malformed_block_fails_closed_and_logs_once(home, text, caplog):
    _policy(home, text)
    with kbc.connect() as conn:
        for _ in range(2):
            with pytest.raises(pol.OverrideRefused):
                kb.create_task(conn, title="b", assignee="builder",
                               model_override="gpt-6.2-astra", provider_override="openai-codex")
        assert kb.create_task(conn, title="c", assignee="builder",
                              model_override="opus", provider_override=CLAUDE)
    assert len([r for r in caplog.records if "malformed" in r.getMessage()]) == 1


def test_dispatch_drops_disallowed_override_and_records_event(home, monkeypatch):
    _spawnable(monkeypatch)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="r", assignee="reviewer",
                             model_override="gpt-6.2-astra", provider_override="openai-codex")
        _policy(home, POLICY)  # policy arrives after the card was pinned
        seen = []
        kbd.dispatch_once(conn, spawn_fn=lambda t, w: seen.append((t.model_override, t.provider_override)) or None)
        _assert_dropped(conn, tid, "dispatch")
    assert seen == [(None, None)]


def test_dispatch_drops_override_for_builder_too(home, monkeypatch):
    _spawnable(monkeypatch)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="b", assignee="builder",
                             model_override="gpt-6.2-astra", provider_override="openai-codex")
        _policy(home, POLICY_EMPTY)
        seen = []
        kbd.dispatch_once(conn, spawn_fn=lambda t, w: seen.append(t.model_override) or None)
        _assert_dropped(conn, tid, "dispatch")
    assert seen == [None]


def test_dispatch_keeps_builder_pair_when_configured(home, monkeypatch):
    _spawnable(monkeypatch)
    _policy(home, POLICY)
    with kbc.connect() as conn:
        kb.create_task(conn, title="b", assignee="builder",
                       model_override="gpt-6.2-astra", provider_override="openai-codex")
        seen = []
        kbd.dispatch_once(conn, spawn_fn=lambda t, w: seen.append(t.model_override) or None)
    assert seen == ["gpt-6.2-astra"]


def test_dispatch_keeps_allowed_override(home, monkeypatch):
    _spawnable(monkeypatch)
    _policy(home, POLICY)
    with kbc.connect() as conn:
        kb.create_task(conn, title="b", assignee="builder",
                       model_override="opus", provider_override=CLAUDE)
        seen = []
        kbd.dispatch_once(conn, spawn_fn=lambda t, w: seen.append(t.model_override) or None)
    assert seen == ["opus"]


# --- every handoff / reassign writer drops the pin in its own transaction ---

def test_assign_task_drops_pin(home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="b", assignee="builder")
        _pin(conn, tid)
        _policy(home, POLICY)
        assert kb.assign_task(conn, tid, "reviewer")
        _assert_dropped(conn, tid, "reassign")


def test_request_review_drops_pin_then_review_lane_dispatch_spawns_on_default(home, monkeypatch):
    """The Dec 2 incident path: builder pin -> request_review(reviewer=...) -> reviewer spawn."""
    _spawnable(monkeypatch)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="b", assignee="builder")
        _pin(conn, tid)
        _policy(home, POLICY)
        assert kb.claim_task(conn, tid, claimer="builder:1")
        assert kb.request_review(conn, tid, summary="done", reviewer="reviewer")
        task = kb.get_task(conn, tid)
        assert task.status == "review" and task.assignee == "reviewer"
        _assert_dropped(conn, tid, "request_review")
        seen = []
        kbd.dispatch_once(conn, spawn_fn=lambda t, w: seen.append((t.assignee, t.model_override)) or None)
    assert seen == [("reviewer", None)]


def test_request_review_dispatch_backstop_when_pin_survives(home, monkeypatch):
    """A pin re-applied after the handoff is still stripped at review-lane dispatch."""
    _spawnable(monkeypatch)
    _policy(home, POLICY)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="b", assignee="builder")
        assert kb.claim_task(conn, tid, claimer="builder:1")
        assert kb.request_review(conn, tid, summary="done", reviewer="reviewer")
        _pin(conn, tid)
        seen = []
        kbd.dispatch_once(conn, spawn_fn=lambda t, w: seen.append((t.assignee, t.model_override)) or None)
        _assert_dropped(conn, tid, "dispatch")
    assert seen == [("reviewer", None)]


def test_request_changes_and_reopen_review_drop_pin(home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="b", assignee="builder")
        assert kb.claim_task(conn, tid, claimer="builder:1")
        assert kb.request_review(conn, tid, summary="done", reviewer="reviewer")
        _pin(conn, tid)  # a pin on the review card, illegal once the policy arrives
        _policy(home, POLICY_EMPTY)
        review = kb.claim_review_task(conn, tid, claimer="reviewer:1")
        assert kb.request_changes(conn, tid, reason="fix", expected_run_id=review.current_run_id) == (True, "builder")
        _assert_dropped(conn, tid, "request_changes")

        t2 = kb.create_task(conn, title="b2", assignee="builder")
        assert kb.claim_task(conn, t2, claimer="builder:1")
        assert kb.request_review(conn, t2, summary="done", reviewer="reviewer")
        _pin(conn, t2)
        assert kb.reopen_review_task(conn, t2)  # POLICY_EMPTY is still active
        _assert_dropped(conn, t2, "reopen_review")


def test_specify_and_decompose_drop_pin(home):
    with kbc.connect() as conn:
        t1 = kb.create_task(conn, title="s", triage=True)
        _pin(conn, t1)
        _policy(home, POLICY)
        assert kb.specify_triage_task(conn, t1, assignee="reviewer")
        _assert_dropped(conn, t1, "specify")

        _policy(home, "")
        t2 = kb.create_task(conn, title="d", triage=True)
        _pin(conn, t2)
        _policy(home, POLICY)
        assert decompose_triage_task(conn, t2, root_assignee="reviewer",
                                        children=[{"title": "c", "assignee": "builder"}])
        _assert_dropped(conn, t2, "decompose")


def test_default_assignee_drops_pin(home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="u")
        _pin(conn, tid)
        _policy(home, POLICY)
        assert kbd._apply_default_assignee(conn, tid, "reviewer", dry_run=False)
        _assert_dropped(conn, tid, "default_assignee")


def test_policy_loads_and_fails_closed_without_pyyaml(home, monkeypatch):
    """PyYAML is not a declared dependency: the read must not import it, and a bad config
    must still fail closed instead of raising into create/handoff/dispatch."""
    import sys

    monkeypatch.setitem(sys.modules, "yaml", None)  # `import yaml` now raises ImportError
    assert pol.load_policy() is None  # no config at all: default off
    _policy(home, POLICY)
    loaded = pol.load_policy()
    assert loaded and not loaded.malformed and loaded.per_assignee["builder"]
    assert pol.check_override("reviewer", "gpt-6.2-astra", "openai-codex")
    _policy(home, "kanban: [unclosed\n  override_policy: {")
    bad = pol.load_policy()
    assert bad is not None and bad.malformed
    assert pol.check_override("builder", "gpt-6.2-astra", "openai-codex")  # refused
    assert pol.check_override("builder", "m", CLAUDE) is None
