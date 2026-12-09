"""Optional kanban.override_policy: refuse non-allowed card overrides (default off)."""
from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_override_policy as pol

CLAUDE = "claude-subscription-directsdk-experimental"
POLICY = f"""kanban:
  override_policy:
    allowed_providers: [{CLAUDE}]
    per_assignee:
      builder: {{openai-codex: gpt-6.2-astra}}
"""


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


def test_reviewer_codex_refused_at_create_and_set_model(home):
    _policy(home, POLICY)
    with kbc.connect() as conn:
        with pytest.raises(pol.OverrideRefused, match="openai-codex:gpt-6.2-astra"):
            kb.create_task(conn, title="r", assignee="reviewer",
                           model_override="gpt-6.2-astra", provider_override="openai-codex")
        tid = kb.create_task(conn, title="r", assignee="reviewer")
        with pytest.raises(pol.OverrideRefused, match="allowed"):
            kb.set_model_override(conn, tid, "gpt-6.2-astra", "openai-codex")
        assert kb.set_model_override(conn, tid, "claude-opus", CLAUDE)


def test_builder_exact_pair_passes_wrong_model_refused(home):
    _policy(home, POLICY)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="b", assignee="builder",
                             model_override="gpt-6.2-astra", provider_override="openai-codex")
        assert kb.get_task(conn, tid).model_override == "gpt-6.2-astra"
        with pytest.raises(pol.OverrideRefused):
            kb.create_task(conn, title="b2", assignee="builder",
                           model_override="gpt-6-sol", provider_override="openai-codex")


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
        task = kb.get_task(conn, tid)
        ev = [e for e in kb.list_events(conn, tid) if e.kind == "model_override_refused"]
    assert seen == [(None, None)]
    assert task.model_override is None and task.provider_override is None
    assert len(ev) == 1 and ev[0].payload["assignee"] == "reviewer"
    assert ev[0].payload["provider"] == "openai-codex" and ev[0].payload["model"] == "gpt-6.2-astra"


def test_dispatch_keeps_allowed_override(home, monkeypatch):
    _spawnable(monkeypatch)
    _policy(home, POLICY)
    with kbc.connect() as conn:
        kb.create_task(conn, title="b", assignee="builder",
                       model_override="gpt-6.2-astra", provider_override="openai-codex")
        seen = []
        kbd.dispatch_once(conn, spawn_fn=lambda t, w: seen.append(t.model_override) or None)
    assert seen == ["gpt-6.2-astra"]


def test_reassign_drops_override_not_legal_for_new_assignee(home):
    _policy(home, POLICY)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="b", assignee="builder",
                             model_override="gpt-6.2-astra", provider_override="openai-codex")
        assert kb.assign_task(conn, tid, "reviewer")
        task = kb.get_task(conn, tid)
        kinds = [e.kind for e in kb.list_events(conn, tid)]
    assert task.model_override is None and "model_override_refused" in kinds
