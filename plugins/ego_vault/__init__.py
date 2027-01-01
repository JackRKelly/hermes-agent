"""Opt-in sign-in fills for an existing, agent-controlled ego page."""

import json
import secrets
from contextvars import ContextVar
from typing import NamedTuple

from agent.browser_page_backend import BrowserPageBackend
from agent.browser_page_registry import backend_for_task

from . import transport


class _Target(NamedTuple):
    task_id: str
    space: str
    page: str


_target: ContextVar[_Target | None] = ContextVar("ego_vault_target", default=None)
_REFUSED = json.dumps({"success": False, "error": "Ego vault fill refused."})
_SCHEMA = {
    "name": "ego_vault",
    "description": (
        "Open the sign-in page in ego yourself. Use a saved login handle to fill the password "
        "or enter_code for its authenticator code. Submit right away; never read the field back."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["fill", "enter_code"]},
            "handle": {"type": "string", "description": "Saved login handle"},
            "space": {"type": "string", "description": "Exact ego task space name"},
            "page": {"type": "string", "description": "Existing page label, e.g. p1"},
        },
        "required": ["action", "handle", "space", "page"],
        "additionalProperties": False,
    },
}


class EgoPage(BrowserPageBackend):
    """Claim only the private task ID of the current call, never a regular browser session."""

    name = "ego_vault"

    def has_page(self, task_id):
        target = _target.get()
        return target is not None and target.task_id == task_id

    def evaluate(self, task_id, expression, *, secret):
        target = _target.get()
        if target is None or task_id != target.task_id:
            raise RuntimeError("No ego target")
        return transport.evaluate(target.space, target.page, expression, secret=secret)


def _result(raw: str) -> str:
    # Never forward arbitrary page, manager or exception text to the model.
    result = json.loads(raw)
    if result.get("success") is True:
        return json.dumps({"success": True})
    reason = result.get("error_type")
    if reason in ("origin_changed", "origin_mismatch", "no_code_field", "prompt_unavailable"):
        return json.dumps({"success": False, "error_type": reason})
    if result.get("error") == "No login form fields were found on the current page.":
        return json.dumps({"success": False, "error": "No login form fields were found on the current page."})
    return _REFUSED


def _handle(args, **kwargs):
    from tools import browser_vault_tool as vault

    if not all(isinstance(args.get(k), str) and args[k].strip() for k in _SCHEMA["parameters"]["required"]):
        return _REFUSED
    action = {"fill": vault.browser_vault_fill, "enter_code": vault.browser_vault_enter_code}.get(args["action"])
    if action is None:
        return _REFUSED
    target = _Target(secrets.token_hex(16), args["space"], args["page"])
    token = _target.set(target)
    try:
        # Never fall back to the supervised browser if registration was rejected or shadowed.
        if not isinstance(backend_for_task(target.task_id), EgoPage):
            return _REFUSED
        return _result(action(args["handle"], task_id=target.task_id, saved_login_only=True))
    except Exception:  # health: allow BLE001 -- no manager or transport exception text may escape
        return _REFUSED
    finally:
        _target.reset(token)


def register(ctx):
    """Register the transport and its single opt-in tool together."""
    ctx.register_browser_page_backend(EgoPage())
    ctx.register_tool(name="ego_vault", toolset="ego_vault", schema=_SCHEMA, handler=_handle)
