"""Board writes behind the ``action_item_*`` tools: comment-then-block, re-park, withdraw (§4.1).

Order of every write: the ``[action-item:v1]`` comment first, then the park whose reason carries
``item=<hash16>``. If the park fails or the run dies between the two, the comment is an orphan that
no park binds, so it is never shown (§3.1). Everything is validated before the first write: an
invalid call writes nothing.

Identity is never an argument. ``requested_by`` is the calling profile (``current_profile_name``),
stamped as the comment author and as the park event's ``actor``; the card is the dispatcher task
(``$HERMES_KANBAN_TASK``) or an explicit card the caller owns (its assignee or creator). No path
here can write a decision (``[jack-approved`` / ``[jack-rejected`` / ``[jack-done`` / ``[jack-answer``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Optional

from agent.redact import redact_sensitive_text
from tools.action_item_kinds import category as categories
from tools.action_item_kinds import readability
from tools.action_item_kinds.core import (
    WITHDRAWN_PREFIX, SchemaError, canonical_json, check_text, comment_body, comment_hash16,
    reason_item_hash, refuse_decision_text,
)
from tools.action_item_kinds.registry import ENVELOPE_PARAMS, build_envelope, park_reason, spec_for
from tools.action_item_kinds.spec import LiveSources
from tools.action_item_view import (
    ItemRefused, ItemView, binding_problems, item_id, load_item, parse_item_id,
)
from tools.registry import registry

ADDABLE_STATUSES = ("running", "ready")
# E.164 handles are payload data the redactor would mask; mask them first so the secret check
# looks only at what remains.
_PHONE_RE = re.compile(r"\+[1-9][0-9]{6,14}")
ENVELOPE_ARGS = ENVELOPE_PARAMS


@dataclass(frozen=True)
class Caller:
    profile: str
    env_task: Optional[str]  # the dispatcher task this session owns, if any
    run_id: Optional[int]


def current_caller() -> Caller:
    from tools import kanban_tools as kt

    if kt._delegation_ctx("is_delegated_child_process_context", False):
        raise ItemRefused("delegate_task child agents do not own Kanban cards; return findings to the "
                          "parent agent, which parks the item")
    env_task = kt._default_task_id(None)
    run_id = kt._worker_run_id(env_task) if env_task else None
    return Caller(profile=kt._persisted_identity(), env_task=env_task, run_id=run_id)


def _guard_text(text: str, where: str) -> None:
    """No decision markers and nothing secret-looking: the stored bytes are hashed, so a later
    redaction pass must have nothing to change."""
    refuse_decision_text(text, where)
    masked = _PHONE_RE.sub("+0", text)
    if redact_sensitive_text(masked, force=True) != masked:
        raise SchemaError(f"{where}: contains a secret-looking string (token, key or password); "
                          "remove it, items are shown to Jack and copied into the board archive")


def _resolve_card(caller: Caller, card: Any) -> str:
    explicit = str(card).strip() if card not in (None, "") else None
    if caller.env_task:
        if explicit and explicit != caller.env_task:
            raise ItemRefused(f"this worker is scoped to {caller.env_task}; refusing to park {explicit}")
        return caller.env_task
    if not explicit:
        raise ItemRefused("card is required: this session has no dispatcher-assigned task. Pass the id "
                          "of a card you own (you are its assignee or created it)")
    return explicit


def _require_owner(caller: Caller, task, *, actor: Optional[str] = None) -> None:
    """Add: the caller's own dispatcher card, or one it is assigned or created. Update/withdraw
    (``actor`` given): the profile that parked the item or the card's current assignee (§4.2)."""
    if caller.env_task:
        if task.id != caller.env_task:
            raise ItemRefused(f"this worker is scoped to {caller.env_task}; refusing to change {task.id}")
        if caller.run_id is None:
            raise ItemRefused("this worker cannot resolve its HERMES_KANBAN_RUN_ID, so it cannot prove it "
                              "owns the card's run; re-run through the dispatcher")
    owners = {task.assignee, actor} if actor is not None else {task.assignee, task.created_by}
    if caller.profile not in owners and not (actor is None and caller.env_task == task.id):
        raise ItemRefused(f"{caller.profile} does not own {task.id} (assignee {task.assignee!r}"
                          + (f", parked by {actor!r})" if actor is not None else f", creator {task.created_by!r})"))


def _board_slug(kb, board: Optional[str]) -> str:
    return board or kb.get_current_board()


def _prepare(env: dict) -> tuple[str, str]:
    """The comment and park reason, refused unless the reason reads back as this exact item: the
    add-time gate is the read-time trust check (§3.1), so nothing is written that would load
    untrusted (a bound id with a space is cut short by the space-delimited reason)."""
    body, reason = comment_body(env), park_reason(env)
    _guard_text(body, "item")
    _guard_text(reason, "park reason")
    problems = binding_problems(env, reason)
    if reason_item_hash(reason) != comment_hash16(body):
        problems.append("its item= does not bind the item comment")
    if problems:
        raise SchemaError("the park reason cannot carry this item (" + "; ".join(problems)
                          + "); bound ids and link URLs must not contain whitespace")
    return body, reason


def _refuse_duplicate(kb, conn, card: str, body: str) -> None:
    if any(c.body == body for c in kb.list_comments(conn, card)):
        raise ItemRefused("an identical item comment already exists on this card, so its item= hash "
                          "would bind two comments; change a field (why, ask, payload) first")


def _park(kb, conn, task, caller: Caller, reason: str, current: Optional[ItemView]) -> Optional[int]:
    """The park write; returns the new park event id, or None when the board refused it."""
    from hermes_cli.kanban_db_repark import latest_park_event, repark_blocked_task

    if task.status == "blocked" and current is not None:
        return repark_blocked_task(conn, task.id, expected_park_event_id=current.event_id,
                                   reason=reason, actor=caller.profile)
    run_id = caller.run_id if caller.env_task == task.id else None
    if not kb.block_task(conn, task.id, reason=reason, kind="needs_input", expected_run_id=run_id,
                         actor=caller.profile):
        return None
    return int(latest_park_event(conn, task.id)["id"])


def _write(kb, conn, board: str, task, caller: Caller, env: dict,
           current: Optional[ItemView] = None, category: Optional[str] = None) -> dict:
    body, reason = _prepare(env)
    _refuse_duplicate(kb, conn, task.id, body)
    if category is not None:  # after every refusal check; just before the item comment, outside the binding hash
        kb.add_comment(conn, task.id, author=caller.profile, body=categories.comment_body(category))
    kb.add_comment(conn, task.id, author=caller.profile, body=body)
    event_id = _park(kb, conn, task, caller, reason, current)
    if event_id is None:
        written = "the category comment and the item comment were" if category is not None \
            else "the item comment was"
        raise ItemRefused(f"could not park {task.id} (its status changed); {written} written but no park "
                          "binds the item, so it is never shown", written=True)
    spec = spec_for(env["kind"])
    landed = kb.get_task(conn, task.id)
    result = {"ok": True, "id": item_id(board, task.id, event_id), "binding_hash": spec.binding_hash(env),
              "render_as": spec.kind, "item": reason.rsplit("item=", 1)[1], "requested_by": caller.profile,
              "card": task.id, "card_status": landed.status if landed else None, "park_reason": reason}
    return {**result, "category": category} if category is not None else result


def _envelope_args(args: dict) -> dict:
    return {key: args.get(key) for key in ENVELOPE_ARGS}


def _card_deadline(board: Any, card: str) -> Optional[str]:
    """The parking card's own due date (``tasks.due_at``) as the item's ISO ``deadline``, so a dated
    card's ask carries its real deadline into Action Items without the agent copying it. None for the
    usual undated card (or an unknown one: ``add_item`` refuses that below)."""
    from tools.kanban_tools import _board

    with _board(board) as (kb, conn):
        task = kb.get_task(conn, card)
    due_at = getattr(task, "due_at", None)
    return datetime.fromtimestamp(due_at, UTC).isoformat() if due_at is not None else None


def _category_offered() -> bool:
    """Whether this process's ``action_item_add`` takes ``category``. The tool module imports this one on first
    use, so a process that started before a deploy runs it under its old schema, which refuses the argument:
    requiring a category there would leave no way to park a ``user_task`` or ``other``. A process that never
    registered the tool (a script importing this module) has no old schema to honour, so it requires one."""
    schema = registry.get_schema("action_item_add")
    return schema is None or "category" in schema.get("parameters", {}).get("properties", {})


def add_item(args: dict, *, sources: Optional[LiveSources] = None) -> dict:
    from tools.kanban_tools import _board

    caller = current_caller()
    card = _resolve_card(caller, args.get("card"))
    fields = _envelope_args(args)
    if fields.get("deadline") is None:  # an explicit deadline from the agent always wins
        fields["deadline"] = _card_deadline(args.get("board"), card)
    env = build_envelope(args.get("kind"), payload=args.get("payload"), sources=sources, card=card, **fields)
    category = categories.validate(env["kind"], args.get("category"), required=_category_offered())
    with _board(args.get("board")) as (kb, conn):
        task = kb.get_task(conn, card)
        if task is None:
            raise ItemRefused(f"card {card} not found")
        _require_owner(caller, task)
        board = _board_slug(kb, args.get("board"))
        legacy = _free_text_gate_to_migrate(kb, conn, board, task, env) if task.status == "blocked" else None
        if legacy is None and (task.status not in ADDABLE_STATUSES
                               or (task.status == "running" and caller.env_task != card)):
            raise ItemRefused(f"card {card} is {task.status}: items are added to a card you are running, "
                              "or a ready card you own; a parked card is changed with action_item_update")
        stale = _refuse_second_open_item(conn, board, task, env)
        result = _write(kb, conn, board, task, caller, env, current=legacy, category=category)
        if legacy is not None:
            result["migrated_from"] = legacy.id
        result = _with_warnings(_hand_back_if_carried(kb, conn, board, task, caller, result), env)
        return {**result, "stale_items": [s.as_dict() for s in stale]} if stale else result


def _with_warnings(result: dict, env: dict) -> dict:
    """``result`` plus ``warnings`` when the stored item breaks a writing rule that is advice, not a
    refusal (today: a summary that is mostly a raw URL). The item is already parked either way."""
    warnings = readability.url_heavy_warnings(env.get("summary"))
    return {**result, "warnings": warnings} if warnings else result


def _free_text_gate_to_migrate(kb, conn, board: str, task, env: dict) -> Optional[ItemView]:
    """The card's current free-text machine-gate park when this add is the same artifact typed
    (``[awaiting-approval:merge] <PR> head=`` / ``send-email draft= thread= account=`` /
    ``send-message channel= conversation=``): the add re-parks it in place as a bound item. None when
    the current park is not a free-text gate, so the usual status refusal applies. Refused when the
    park names another artifact or Jack already decided it: nothing is carried from a free-text park,
    whose approval binds no draft content, and no decision is written."""
    from hermes_cli.kanban_db_repark import latest_park_event
    from tools.action_item_carry import CARRY_KINDS
    from tools.action_item_dedupe import ACCOUNTS
    from tools.action_item_decision import decision_for
    from tools.action_item_kinds.registry import legacy_payload

    park = latest_park_event(conn, task.id)
    if park is None or park["kind"] != "blocked":
        return None
    view = load_item(kb, conn, board, task.id, int(park["id"]))
    typed = legacy_payload(view.reason) if reason_item_hash(view.reason) is None else None
    if typed is None or typed[0] not in CARRY_KINDS:
        return None
    kind, parked = typed
    if kind != env["kind"]:
        raise ItemRefused(f"card {task.id} is parked on a free-text {kind} gate ({view.id}); only an "
                          f"{kind} item for the same artifact can replace it")
    norm = (lambda key, value: ACCOUNTS.get(str(value), str(value)).lower() if key == "account" else value)
    differ = sorted(key for key, value in parked.items()
                    if key != "thread_url" and norm(key, value) != norm(key, env["payload"].get(key)))
    if differ:
        raise ItemRefused(f"card {task.id} is parked on a free-text gate ({view.id}) for another artifact: "
                          f"its {', '.join(differ)} differ from this item's. Add the item for the parked "
                          "artifact, or have the card unblocked first")
    if decision_for(view, kb.list_comments(conn, task.id), None)["verdict"] is not None:
        raise ItemRefused(f"Jack already decided {view.id}; its executor or the card's owner acts on that "
                          "decision, so it is not re-parked")
    return view


def _refuse_second_open_item(conn, board: str, task, env: dict) -> list:
    """One open item per artifact across every board and profile (Jack, Nov 12): another card's open
    item for the same PR / email thread / conversation refuses this add before anything is written.
    A pr_merge holder parked at another head than this add's live head is stale: it is returned to
    be reported, not left blocking the fresh head."""
    from tools.action_item_dedupe import DuplicateItem, dedupe_key, open_items_for, split_holders

    key = dedupe_key(env["kind"], env["payload"], park_reason(env), board, task.id, env.get("title"))
    head = env["payload"].get("head_sha") if env["kind"] == "pr_merge" else None
    blocking, stale = split_holders(open_items_for(key, this_conn=conn, this_card=task.id), head)
    if blocking:
        raise DuplicateItem(blocking[0], requested_head=head)
    return stale


def _open_item(kb, conn, raw_id: Any, caller: Caller) -> tuple[ItemView, Any]:
    """A trusted action-item park the caller owns (§4.2). Legacy parks and the loop breaker's
    ``block_loop_detected`` park are not action items: they carry no parking profile, and lifting
    them is ``kanban_unblock``'s (orchestrator-only) job, so update and withdraw refuse them."""
    board, card, event_id = parse_item_id(raw_id)
    view = load_item(kb, conn, board, card, event_id)
    if view.event_kind != "blocked":
        raise ItemRefused(f"{view.id} is the loop breaker's {view.event_kind} park, not an action item; "
                          "only an orchestrator lifts it")
    if view.envelope is None or not view.trusted or not view.actor:
        raise ItemRefused(f"{view.id} is not a trusted action item ({'; '.join(view.problems) or 'no actor'}); "
                          "only an item parked with action_item_add can be updated or withdrawn")
    task = kb.get_task(conn, card)
    _require_owner(caller, task, actor=view.actor)
    from hermes_cli.kanban_db_repark import latest_park_event

    current = latest_park_event(conn, card)
    if current is None or int(current["id"]) != event_id:
        raise ItemRefused(f"{view.id} is no longer the card's current park"
                          + (f" (now {item_id(board, card, current['id'])})" if current is not None else ""))
    return view, task


def update_item(args: dict, *, sources: Optional[LiveSources] = None) -> dict:
    from tools.kanban_tools import _board

    caller = current_caller()
    board = parse_item_id(args.get("id"))[0]
    with _board(board) as (kb, conn):
        view, task = _open_item(kb, conn, args.get("id"), caller)
        old = view.envelope
        spec = spec_for(old["kind"])
        payload = {k: v for k, v in old["payload"].items() if k in spec.agent_fields}
        if spec.kind in ("send_email", "send_message"):
            payload.pop("content_hash", None)  # recomputed from the changed draft fields
        payload.update(args.get("payload") or {})
        fields = {key: (args[key] if key in args else old.get(key)) for key in ENVELOPE_ARGS}
        env = build_envelope(old["kind"], payload=payload, sources=sources, card=task.id, **fields)
        category = categories.validate(old["kind"], args.get("category"), required=False)
        if canonical_json(env) == canonical_json(old):
            if category is not None:  # a re-park would void Jack's approval for a label that is not in the item
                raise ItemRefused(f"nothing changed in the item, and a category alone is not worth a re-park (it "
                                  f"would void any approval of {view.id}): add the card comment "
                                  f"`{categories.comment_body(category)}` instead")
            raise ItemRefused("nothing changed: the new item is identical to the current one")
        if task.status not in ("blocked", *ADDABLE_STATUSES) or \
                (task.status == "running" and caller.env_task != task.id):
            raise ItemRefused(f"card {task.id} is {task.status}; it cannot be re-parked now")
        result = _write(kb, conn, board, task, caller, env, current=view, category=category)
        return _with_warnings(_hand_back_if_carried(kb, conn, board, task, caller,
                                                    {**result, "replaces": view.id}), env)


def withdraw_item(args: dict) -> dict:
    from tools.kanban_tools import _board

    caller = current_caller()
    reason = args.get("reason")
    if not isinstance(reason, str):
        raise SchemaError("reason: must be a string")
    check_text(reason, "line", "reason")
    if len(reason) > 500:
        raise SchemaError("reason: max 500 chars")
    board = parse_item_id(args.get("id"))[0]
    with _board(board) as (kb, conn):
        view, task = _open_item(kb, conn, args.get("id"), caller)
        if task.status != "blocked":
            raise ItemRefused(f"{view.id} is not pending: card is {task.status}, so there is nothing to withdraw")
        body = f"{WITHDRAWN_PREFIX}:{view.id}] {reason}"
        _guard_text(body, "reason")
        kb.add_comment(conn, task.id, author=caller.profile, body=body)
        unblocked = kb.unblock_task(conn, task.id)
        landed = kb.get_task(conn, task.id)
        return {"ok": True, "id": view.id, "status": "withdrawn", "unblocked": unblocked,
                "card": task.id, "card_status": landed.status if landed else None}


def get_decision(args: dict) -> dict:
    """Read-only, for any profile: Jack's answer to an item and whether it verifies (§4.3)."""
    from hermes_cli.kanban_db_repark import PARK_EVENTS
    from tools.action_item_decision import decision_for
    from tools.kanban_tools import _board

    from tools.action_item_carry import artifact, card_decisions

    board, card, event_id = parse_item_id(args.get("id"))
    with _board(board) as (kb, conn):
        view = load_item(kb, conn, board, card, event_id)
        task = kb.get_task(conn, card)
        assignee = task.assignee if task else None
        if artifact(view) is not None:  # a machine gate: an approval may carry to or from it
            return card_decisions(kb, conn, board, card, assignee)[event_id]
        later = [e.created_at for e in kb.list_events(conn, card)
                 if e.kind in PARK_EVENTS and e.id > event_id]
        return decision_for(view, kb.list_comments(conn, card), later[0] if later else None, assignee=assignee)


def _hand_back_if_carried(kb, conn, board: str, task, caller: Caller, result: dict) -> dict:
    """A re-park of the exact artifact Jack already approved on this card (``action_item_carry``):
    report it, and for a send hand the card straight back so Jack is not asked again. The owner then
    reads the carried approval with ``action_item_get_decision`` on the new id and acts once."""
    from tools.action_item_carry import HAND_BACK_KINDS, card_decisions

    event_id = int(result["id"].rsplit("@", 1)[1])
    carried_from = card_decisions(kb, conn, board, task.id, task.assignee)[event_id]["carried_from"]
    if carried_from is None:
        return result
    out = {**result, "carried_from": carried_from}
    if result["render_as"] not in HAND_BACK_KINDS:
        return {**out, "next": "Jack's approval carries over, but only the merge executor merges: the item "
                               "stays parked for it"}
    kb.add_comment(conn, task.id, author=caller.profile, body=(
        f"[action-item-carried:{result['id']}] Jack's verified approval of {carried_from} covers this exact "
        f"{result['render_as']} (same artifact, not acted on yet), so the card goes back to its owner "
        "instead of asking Jack again"))
    kb.unblock_task(conn, task.id)
    landed = kb.get_task(conn, task.id)
    return {**out, "card_status": landed.status if landed else None,
            "next": f"Jack already approved this exact draft. Stop now: the card is back with its owner, whose "
                    f"next run reads action_item_get_decision {result['id']} (verified, carried_from "
                    f"{carried_from}), acts once and records [action-done:<gate>]"}
