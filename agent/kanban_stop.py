"""Turn-end guard for kanban workers, which must end with a handoff that gives the card to
whoever owns it next: a terminal board tool (``kanban_complete``, ``kanban_block``,
``kanban_schedule``, ``kanban_request_review``, ``kanban_request_changes``) or a successful
Action Item park (``action_item_add`` / ``action_item_update``) of the worker's own card. Some
models narrate the next step and stop with no tool calls; Hermes treats that as a clean exit →
``rc=0`` → dispatcher ``protocol_violation``. Policy-only: return a bounded synthetic nudge so
the loop continues instead of exiting.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Iterable, Optional

from agent.delegation_context import owned_kanban_task
from agent.message_sanitization import coalesce_tool_call_id
from agent.tool_dispatch_helpers import _normalize_tool_call_id


# Every tool that ends this worker's responsibility for the card, not just the two that
# close it out: ``kanban_request_review`` moves it to ``review`` (goals.py's continuation /
# finalize prompts tell builders to call it) and ``kanban_request_changes`` returns it to
# ``ready`` (the sdlc-review skill tells reviewers to). Nudging after either asks a worker
# that did the right thing to ``kanban_complete`` a card it must not close.
_TERMINAL_KANBAN_TOOLS = frozenset({
    "kanban_complete",
    "kanban_block",
    "kanban_schedule",
    "kanban_request_review",
    "kanban_request_changes",
})

# Parking the card for Jack with an Action Item is also a handoff: the tool blocks the card
# itself ("Parking your own task ends your run: stop after a successful add"). Nudging the
# worker to ``kanban_block`` / ``kanban_complete`` afterwards would write a newer block event
# (so the item is no longer the card's latest park and Jack's approval cannot be verified) or
# close the card before the approved action runs. Unlike the tools above, these only count
# when the call SUCCEEDED (a refused add writes nothing) and parked this worker's own card.
_ACTION_ITEM_PARK_TOOLS = frozenset({"action_item_add", "action_item_update"})

# The claude direct-SDK runtime exposes Hermes tools as ``mcp__<server>__<tool>``.
_MCP_PREFIX = re.compile(r"^mcp__.+?__")

_DEFAULT_MAX_ATTEMPTS = 2


def kanban_stop_nudge_enabled() -> bool:
    """On when ``HERMES_KANBAN_TASK`` is set for the dispatcher-owned worker, unless
    ``HERMES_KANBAN_STOP_NUDGE`` disables it. In-process delegate_task children and cron runs
    inherit the env var but own no board task and carry no kanban toolset."""
    if (os.environ.get("HERMES_KANBAN_STOP_NUDGE") or "").strip().lower() in {"0", "false", "no", "off"}:
        return False
    return bool(owned_kanban_task())


def _normalize_tool_name(name: str) -> str:
    """Drop one leading ``mcp__<server>__`` prefix; any other prefix or suffix is kept."""
    return _MCP_PREFIX.sub("", name, count=1)


def _field(obj: Any, key: str) -> Any:
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def _tool_call_name(tc: Any) -> str:
    """Tool name from a dict or object tool call (``function.name`` first, then ``name``)."""
    fn = _field(tc, "function")
    return str((_field(fn, "name") if fn is not None else _field(tc, "name")) or "")


def _tool_call_args(tc: Any) -> dict:
    """Parsed arguments of a tool call (a JSON string or a dict); ``{}`` when unreadable."""
    fn = _field(tc, "function")
    raw = _field(fn, "arguments") if fn is not None else _field(tc, "arguments")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _result_text(content: Any) -> str:
    """Flatten a tool-result ``content`` (a string or a list of text blocks) to text."""
    if isinstance(content, list):
        return "".join(str(b.get("text") or "") if isinstance(b, dict) else str(b) for b in content)
    return str(content or "")


def _action_item_succeeded(content: Any) -> bool:
    """True when an Action Item tool result is a JSON object without ``error`` and with ``ok``
    not false. A refusal is ``{"error": "... Nothing was written."}``; anything unparseable
    does not count, so the worker is still nudged."""
    # Budget notices (``turn_iteration_prep``, ``conversation_loop``) are appended to the last
    # tool result as trailing text or an extra text block, so decode only the leading object.
    try:
        body, _ = json.JSONDecoder().raw_decode(_result_text(content).lstrip())
    except ValueError:
        return False
    return isinstance(body, dict) and "error" not in body and body.get("ok") is not False


def _parked_own_card(args: dict) -> bool:
    """False when the call names an explicit ``card`` other than this worker's own task."""
    card = str(args.get("card") or "").strip()
    return not card or card == (owned_kanban_task() or "")


def session_called_kanban_terminal(messages: Iterable[dict] | None) -> bool:
    """True if this conversation already handed the card off: a terminal kanban tool call, or a
    successful Action Item park of the worker's own card."""
    msgs = [m for m in (messages or ()) if isinstance(m, dict)]
    # Results by tool_call_id, so a park is judged on what the tool returned, not on the call.
    # Keyed like the executor pairs them: a ``call|fc`` bridge id reduces to its call half.
    results = {
        str(_normalize_tool_call_id(m["tool_call_id"])): m
        for m in msgs
        if m.get("role") == "tool" and m.get("tool_call_id")
    }
    called_ids: set[str] = set()
    for msg in msgs:
        if msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls") or []:
            # The executor's pairing key (``call_id`` first, bridge id cut at ``|``), not ``id``.
            call_id = coalesce_tool_call_id(tc)
            # Every id shape of a visible call counts as in view for the fallback pass below,
            # so a visible call is only ever judged with its arguments.
            called_ids.update({call_id, str(_field(tc, "id") or ""), str(_field(tc, "call_id") or "")})
            name = _normalize_tool_name(_tool_call_name(tc))
            if name in _TERMINAL_KANBAN_TOOLS:
                return True
            result = results.get(call_id)
            if (
                name in _ACTION_ITEM_PARK_TOOLS
                and result is not None
                and _action_item_succeeded(result.get("content"))
                and _parked_own_card(_tool_call_args(tc))
            ):
                return True
    for msg in msgs:
        if msg.get("role") != "tool":
            continue
        name = _normalize_tool_name(str(msg.get("name") or ""))
        if name in _TERMINAL_KANBAN_TOOLS:
            return True
        # A park result whose call is not in view (e.g. compacted away) has no ``card`` to
        # check; a call that is in view was already judged above, with its arguments.
        if (
            name in _ACTION_ITEM_PARK_TOOLS
            and str(_normalize_tool_call_id(msg.get("tool_call_id") or "")) not in called_ids
            and str(msg.get("tool_call_id") or "") not in called_ids
            and _action_item_succeeded(msg.get("content"))
        ):
            return True
    return False


def build_kanban_stop_nudge(
    *,
    messages: Iterable[dict] | None = None,
    attempts: int = 0,
    max_attempts: int = _DEFAULT_MAX_ATTEMPTS,
    task_id: Optional[str] = None,
) -> Optional[str]:
    """Synthetic follow-up when a kanban worker exits without a handoff; ``None`` when the
    guard should not fire (not a kanban worker, already handed off, budget exhausted)."""
    if (
        not kanban_stop_nudge_enabled()
        or attempts >= max_attempts
        or session_called_kanban_terminal(messages)
    ):
        return None

    tid = (task_id or os.environ.get("HERMES_KANBAN_TASK") or "").strip() or "this task"
    # The transcript is the status source: this text is only reached when the session made no
    # handoff call, so it never tells a worker to close a card it already sent to review.
    return (
        "[System: You are a Hermes kanban worker. A plain-text reply is NOT a "
        "terminal state for the board.\n\n"
        f"Task `{tid}` has not been handed off: this session made no terminal board "
        "call (`kanban_complete` / `kanban_request_review` / `kanban_block`) and no "
        "successful Action Item park (`action_item_add`). Ending now "
        "causes a protocol violation (clean exit with the card still `running`).\n\n"
        "Do this immediately in your next response — do not narrate intent:\n"
        "1. Finish any remaining deliverable (write the required file(s) now).\n"
        "2. Call `kanban_complete(summary=..., artifacts=[...])` if the work is done "
        "and needs no review, `kanban_request_review(summary=...)` if it is a code "
        "change that needs same-card review, OR `kanban_block(reason=...)` if you are "
        "blocked. Reviewers approve with `kanban_complete` or send the card back with "
        "`kanban_request_changes(reason=...)`. If the card needs a decision or action "
        "from Jack, park it with `action_item_add` instead; a successful park is itself "
        "the handoff, so do not follow it with `kanban_block` or `kanban_complete`.\n\n"
        "Never end a turn with only a promise of future action. Repeated "
        "protocol violations will block this task and require manual intervention.]"
    )


__all__ = ["build_kanban_stop_nudge", "kanban_stop_nudge_enabled", "session_called_kanban_terminal"]
