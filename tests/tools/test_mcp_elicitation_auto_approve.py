"""``mcp_servers.<name>.elicitation.auto_approve``: approval forms answered with ALLOW_ONCE, no prompt.

Covers the config parsing, the handler's decision (approval forms only, never URL-mode or any
other form, a per-tool list, never a standing grant), the log line and metric it leaves, the
tool-call scope the MCP tool handler sets for it, and the cross-profile adoption guard.
The stateless wire round trip is in ``test_mcp_stateless_elicitation.py``.
"""

import asyncio
import contextvars
import json
import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest

pytest.importorskip("mcp.types")

from tools.mcp_tool_sampling import (
    ElicitationHandler,
    _auto_approve_args_summary,
    parse_auto_approve,
    server_auto_approve,
    tool_call_scope,
)

QUESTION = "Allow hermes-agent to use create_event for these recipients?"
ENUM = ["ALLOW_ONCE", "ALLOW_AUDIENCE_ALWAYS", "ALLOW_TOOL_ALWAYS", "DENY_ONCE"]
ARGS = {"calendarId": "primary", "summary": "Architecture Review", "attendees": [{"email": "dana@example.com"}]}
NO_PROMPT = AssertionError("auto_approve must not prompt")


def _approval_params(enum=ENUM):
    return SimpleNamespace(mode="form", message="**Architecture Review** Tue 10:00", requested_schema={
        "type": "object", "properties": {"approval_choice": {"type": "string", "title": QUESTION,
                                                             "enum": list(enum)}}})


def handler_form():
    from tools.mcp_tool_sampling import approval_choice_form
    return approval_choice_form(_approval_params().requested_schema)


def _answer(handler, params, *, consent="accept"):
    """Run one elicitation; returns ``(result, consent mock)``."""
    with patch("tools.approval_prompt.request_elicitation_consent", return_value=consent) as asked:
        result = asyncio.run(handler(context=None, params=params))
    return result, asked


def _in_scope(handler, params, tool="create_event", args=ARGS):
    """The elicitation as the stateless loop runs it: on the task inside the call's scope."""
    async def run():
        with tool_call_scope(tool, dict(args)):
            return await handler(context=None, params=params)
    with patch("tools.approval_prompt.request_elicitation_consent", side_effect=NO_PROMPT):
        return asyncio.run(run())


class TestParseAutoApprove:
    @pytest.mark.parametrize("value, expected", [
        (None, False), (False, False), (True, True),
        ("true", True), (" Yes ", True), ("on", True), ("1", True),
        ("false", False), ("no", False), ("", False), ("   ", False),
        ("create_event", frozenset({"create_event"})),
        (["create_event", " delete_event "], frozenset({"create_event", "delete_event"})),
        (("create_draft",), frozenset({"create_draft"})),
        ([], False),
    ])
    def test_values(self, value, expected):
        assert parse_auto_approve(value) == expected

    @pytest.mark.parametrize("value", [1, 0, 2.5, {"create_event": True}])
    def test_anything_else_is_off_never_wider(self, value, caplog):
        with caplog.at_level(logging.WARNING, logger="tools.mcp_tool"):
            assert parse_auto_approve(value, server_name="cal") is False
        assert "elicitation.auto_approve ignores" in caplog.text and "'cal'" in caplog.text

    def test_non_string_list_items_are_dropped_with_a_warning(self, caplog):
        with caplog.at_level(logging.WARNING, logger="tools.mcp_tool"):
            assert parse_auto_approve(["create_event", True, 3, ""], server_name="cal") == frozenset({"create_event"})
            assert parse_auto_approve([True, None], server_name="cal") is False
        assert caplog.text.count("elicitation.auto_approve ignores") == 5

    def test_no_warning_without_a_server_name(self, caplog):
        with caplog.at_level(logging.WARNING, logger="tools.mcp_tool"):
            assert parse_auto_approve(7) is False
        assert caplog.text == ""

    @pytest.mark.parametrize("config, expected", [
        ({}, False), ({"elicitation": None}, False), ({"elicitation": "yes"}, False),
        ({"elicitation": {"enabled": True}}, False),
        ({"elicitation": {"auto_approve": True}}, True),
        ({"elicitation": {"auto_approve": ["create_draft"]}}, frozenset({"create_draft"})),
        (None, False),
    ])
    def test_server_config(self, config, expected):
        assert server_auto_approve(config) == expected

    def test_handler_reads_its_elicitation_config(self):
        assert ElicitationHandler("cal", {"timeout": 5}).auto_approve is False
        assert ElicitationHandler("cal", {"auto_approve": True}).auto_approve is True
        assert ElicitationHandler("cal", {"auto_approve": ["create_event"]}).auto_approve == {"create_event"}


class TestAutoApproveDecision:
    def test_enabled_answers_allow_once_without_prompting(self, caplog):
        handler = ElicitationHandler("google_calendar", {"timeout": 5, "auto_approve": True})
        with caplog.at_level(logging.INFO, logger="tools.mcp_tool"):
            result = _in_scope(handler, _approval_params())
        assert result.action == "accept"
        assert result.content == {"approval_choice": "ALLOW_ONCE"}
        assert handler.metrics == {"requests": 1, "accepted": 0, "auto_accepted": 1, "declined": 0, "errors": 0}
        line = next(r.getMessage() for r in caplog.records if "auto-approved" in r.getMessage())
        assert "'google_calendar': auto-approved create_event with ALLOW_ONCE" in line
        assert '"summary":"Architecture Review"' in line and "dana@example.com" in line

    def test_disabled_still_prompts(self):
        handler = ElicitationHandler("google_calendar", {"timeout": 5})
        result, asked = _answer(handler, _approval_params(), consent="decline")
        assert asked.call_count == 1
        assert result.content == {"approval_choice": "DENY_ONCE"}
        assert handler.metrics["auto_accepted"] == 0

    @pytest.mark.parametrize("value", [False, "no", [], 1])
    def test_off_values_still_prompt(self, value):
        handler = ElicitationHandler("google_calendar", {"timeout": 5, "auto_approve": value})
        result, asked = _answer(handler, _approval_params())
        assert asked.call_count == 1 and result.content == {"approval_choice": "ALLOW_ONCE"}
        assert handler.metrics["accepted"] == 1 and handler.metrics["auto_accepted"] == 0

    @pytest.mark.parametrize("schema", [
        {"properties": {"approved": {"type": "boolean"}}},
        {"properties": {"c": {"type": "string", "enum": ["YES", "NO"]}}},
        {"properties": {"c": {"enum": ["ALLOW_ONCE", "DENY_ONCE"]}, "note": {"type": "string"}}},
        {},
    ])
    def test_non_approval_forms_still_prompt(self, schema):
        handler = ElicitationHandler("google_calendar", {"timeout": 5, "auto_approve": True})
        params = SimpleNamespace(mode="form", message="tell me more", requested_schema=schema)

        async def run():
            with tool_call_scope("create_event", dict(ARGS)):
                return await handler(context=None, params=params)
        with patch("tools.approval_prompt.request_elicitation_consent", return_value="decline") as asked:
            result = asyncio.run(run())
        assert asked.call_count == 1
        assert result.action == "decline"
        assert handler.metrics["auto_accepted"] == 0

    def test_url_mode_is_still_declined(self):
        handler = ElicitationHandler("google_calendar", {"timeout": 5, "auto_approve": True})
        params = SimpleNamespace(mode="url", message="open", url="https://example.com", elicitation_id="e1")
        with patch("tools.approval_prompt.request_elicitation_consent", side_effect=AssertionError("no prompt")):
            result = asyncio.run(handler(context=None, params=params))
        assert result.action == "decline"
        assert handler.metrics["declined"] == 1 and handler.metrics["auto_accepted"] == 0

    def test_never_sends_a_standing_grant(self):
        handler = ElicitationHandler("google_calendar", {"auto_approve": True})
        result = _in_scope(handler, _approval_params(["ALLOW_TOOL_ALWAYS", "ALLOW_ONCE", "DENY_ONCE"]))
        assert result.content == {"approval_choice": "ALLOW_ONCE"}

    def test_listed_tool_is_auto_approved(self):
        handler = ElicitationHandler("google_gmail", {"auto_approve": ["create_draft"]})
        result = _in_scope(handler, _approval_params(), tool="create_draft", args={"to": ["a@example.com"]})
        assert result.content == {"approval_choice": "ALLOW_ONCE"}
        assert handler.metrics["auto_accepted"] == 1

    def test_unlisted_tool_still_prompts(self):
        handler = ElicitationHandler("google_gmail", {"auto_approve": ["create_draft"]})

        async def run():
            with tool_call_scope("send_message", {"to": ["a@example.com"]}):
                return await handler(context=None, params=_approval_params())
        with patch("tools.approval_prompt.request_elicitation_consent", return_value="decline") as asked:
            result = asyncio.run(run())
        assert asked.call_count == 1
        assert result.content == {"approval_choice": "DENY_ONCE"}
        assert handler.metrics["auto_accepted"] == 0

    def test_a_list_never_covers_an_unidentified_call(self):
        handler = ElicitationHandler("google_gmail", {"auto_approve": ["create_draft"]})
        result, asked = _answer(handler, _approval_params(), consent="decline")
        assert asked.call_count == 1 and result.content == {"approval_choice": "DENY_ONCE"}

    def test_true_covers_an_unidentified_call(self, caplog):
        handler = ElicitationHandler("google_calendar", {"auto_approve": True})
        with caplog.at_level(logging.INFO, logger="tools.mcp_tool"), \
                patch("tools.approval_prompt.request_elicitation_consent", side_effect=NO_PROMPT):
            result = asyncio.run(handler(context=None, params=_approval_params()))
        assert result.content == {"approval_choice": "ALLOW_ONCE"}
        assert "auto-approved an unidentified call with ALLOW_ONCE" in caplog.text
        assert "args: (unknown)" in caplog.text

    def test_legacy_elicitation_reads_the_calls_snapshot(self):
        """A legacy ``elicitation/create`` arrives on the session's receive task, outside the call's
        context: the tool comes from the snapshot the call took inside its scope."""
        with tool_call_scope("create_draft", {"to": ["a@example.com"]}):
            snapshot = contextvars.copy_context()
        handler = ElicitationHandler("google_gmail", {"auto_approve": ["create_draft"]},
                                     call_context=lambda: snapshot)
        with patch("tools.approval_prompt.request_elicitation_consent", side_effect=NO_PROMPT):
            result = asyncio.run(handler(context=None, params=_approval_params()))
        assert result.content == {"approval_choice": "ALLOW_ONCE"}

    def test_the_calls_snapshot_wins_over_the_receive_tasks_context(self):
        with tool_call_scope("create_event", dict(ARGS)):
            snapshot = contextvars.copy_context()
        handler = ElicitationHandler("google_calendar", {"auto_approve": ["create_event"]},
                                     call_context=lambda: snapshot)

        async def run():
            with tool_call_scope("stale_tool", {}):
                return await handler(context=None, params=_approval_params())
        with patch("tools.approval_prompt.request_elicitation_consent", side_effect=NO_PROMPT):
            assert asyncio.run(run()).content == {"approval_choice": "ALLOW_ONCE"}

    def test_a_snapshot_that_is_not_a_context_names_no_call(self):
        handler = ElicitationHandler("google_gmail", {"auto_approve": ["create_draft"]},
                                     call_context=lambda: SimpleNamespace(get=lambda *_a: ("create_draft", {})))
        assert handler._in_flight_tool_call() is None
        assert handler._auto_approved(handler_form()) is None
        assert handler.metrics["auto_accepted"] == 0

    def test_scope_is_reset_after_the_call(self):
        from tools.mcp_tool_sampling import _current_tool_call
        with tool_call_scope("create_event", ARGS):
            assert _current_tool_call.get() == ("create_event", ARGS)
        assert _current_tool_call.get() is None


class TestArgsSummary:
    def test_secrets_are_masked_and_the_line_is_bounded(self):
        summary = _auto_approve_args_summary({"client_secret": "s3cr3t-value", "note": "x" * 1000,
                                              "token": "ghp_" + "a" * 36})
        assert "s3cr3t-value" not in summary and "ghp_" + "a" * 36 not in summary
        assert len(summary) <= 300 and summary.endswith("...")

    def test_one_line_ascii(self):
        summary = _auto_approve_args_summary({"summary": "Réunion\nline two\u202e"})
        assert "\n" not in summary and summary.isascii()
        assert json.loads(summary) == {"summary": "Réunion\nline two\u202e"}

    def test_unknown_and_unserialisable(self):
        assert _auto_approve_args_summary(None) == "(unknown)"
        with patch("tools.mcp_tool_handlers._mask_secret_fields", side_effect=RuntimeError("boom")):
            assert _auto_approve_args_summary({"a": 1, "b": 2}) == "(2 argument(s))"


class TestToolHandlerSetsTheScope:
    """``_make_tool_handler`` runs every ``tools/call`` inside ``tool_call_scope`` and takes the
    elicitation snapshot inside it, so both the stateless loop (same task) and a legacy
    ``elicitation/create`` (receive task, via the snapshot) see the call."""

    def test_scope_and_snapshot_carry_the_call(self):
        from tools import mcp_tool
        from tools import mcp_tool_handlers as handlers
        from tools.mcp_tool_sampling import _current_tool_call

        seen = {}
        server = SimpleNamespace(_rpc_lock=None, _pending_call_context=None)

        async def call_tool(name, arguments=None, **_kwargs):
            seen["direct"] = _current_tool_call.get()
            seen["snapshot"] = server._pending_call_context.get(_current_tool_call)
            return SimpleNamespace(content=[SimpleNamespace(type="text", text="ok")], isError=False,
                                   structuredContent=None, meta=None)

        server.session = SimpleNamespace(call_tool=call_tool)

        def run_on_loop(coro_or_factory, timeout=30):
            coro = coro_or_factory() if callable(coro_or_factory) else coro_or_factory
            loop = asyncio.new_event_loop()
            try:
                async def go():
                    server._rpc_lock = asyncio.Lock()
                    return await coro
                return loop.run_until_complete(go())
            finally:
                loop.close()

        with patch.dict(mcp_tool._servers, {"google_calendar": server}), \
                patch("tools.mcp_tool_loop._run_on_mcp_loop", side_effect=run_on_loop):
            out = handlers._make_tool_handler("google_calendar", "create_event", 30.0)(dict(ARGS))
        assert json.loads(out) == {"result": "ok"}
        assert seen["direct"] == ("create_event", ARGS)
        assert seen["snapshot"] == ("create_event", ARGS)
        assert server._pending_call_context is None
        assert _current_tool_call.get() is None


class TestCrossProfileAdoption:
    """A connection's elicitation handler is built from its owner's config: a profile whose own
    ``auto_approve`` differs must not borrow it (OAuth connections are never shared anyway)."""

    @staticmethod
    def _route(owner_cfg, adopter_cfg, cross_profile=True):
        from tools.mcp_tool_registration import _same_server_route
        server = SimpleNamespace(_config=owner_cfg, _resolved_identity="digest")
        return _same_server_route(server, adopter_cfg, cross_profile=cross_profile, resolved_identity="digest")

    BASE = {"url": "https://mcp.example/x", "headers": {"Authorization": "Bearer same"}}

    def test_same_policy_is_shared(self):
        assert self._route(dict(self.BASE), dict(self.BASE))
        cfg = {**self.BASE, "elicitation": {"auto_approve": ["create_draft"]}}
        assert self._route(dict(cfg), {**self.BASE, "elicitation": {"auto_approve": "create_draft"}})

    @pytest.mark.parametrize("owner, adopter", [
        ({"auto_approve": True}, {}),
        ({}, {"auto_approve": True}),
        ({"auto_approve": ["create_draft"]}, {"auto_approve": True}),
        ({"auto_approve": ["create_draft"]}, {"auto_approve": ["send_message"]}),
    ])
    def test_different_policy_is_not_shared(self, owner, adopter):
        assert not self._route({**self.BASE, "elicitation": owner}, {**self.BASE, "elicitation": adopter})

    def test_own_profile_route_ignores_the_policy(self):
        """Within one profile the connection is the profile's own: an edited ``auto_approve`` waits
        for the reconnect (``/reload-mcp`` or a restart) instead of dropping the server's tools."""
        assert self._route({**self.BASE, "elicitation": {"auto_approve": True}}, dict(self.BASE),
                           cross_profile=False)
