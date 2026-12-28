"""Action item categories: the one table behind the tool text, the validation and the refusals.

A category is not part of the item. For ``user_task`` and ``other`` (where the kind alone does not say
what Jack is being asked to do) the tool writes a card comment ``[action-category] <value>`` right
before the item comment. The envelope, the payload schemas and the binding hash stay untouched on
purpose: an app that has not learned about categories ignores a comment, whereas an unknown envelope
field would hide Approve. The app reads the newest such line whose value is allowed for the kind.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from tools.action_item_kinds.core import SchemaError

MARKER = "[action-category]"


@dataclass(frozen=True)
class Category:
    value: str
    meaning: str
    kinds: tuple[str, ...]  # the item kinds this value is allowed on


# Order matters: it is the order of the tool text and of every refusal. When an ask fits two values,
# the earlier one in this table wins (in_person, then money).
CATEGORIES: tuple[Category, ...] = (
    Category("in_person", "Jack must be somewhere or touch something (mail a form, plug in a cable)",
             ("user_task",)),
    Category("computer", "he does it himself online (sign in, run a command, submit a form)", ("user_task",)),
    Category("money", "pay, buy, refund, or cancel something with a cost", ("user_task", "other")),
    Category("merge", "a merge he makes himself on GitHub", ("pr_merge", "user_task")),
    Category("linkedin", "a LinkedIn post", ("other",)),
    Category("message", "another external post or message", ("send_email", "send_message", "other")),
    Category("approval", "anything else an agent does after his yes (deploy, restart, account or config change)",
             ("other",)),
    Category("decision", "Jack answers questions", ("design_decision",)),
)

# Kinds that name no single category, so the agent must pick one and the tool stores it.
REQUIRED_KINDS = ("user_task", "other")
FIXED_KINDS = ("pr_merge", "send_email", "send_message", "design_decision")


def allowed(kind: str) -> tuple[Category, ...]:
    return tuple(c for c in CATEGORIES if kind in c.kinds)


def _choices(kind: str) -> str:
    return "; ".join(f"{c.value} = {c.meaning}" for c in allowed(kind))


def validate(kind: str, value: Any, *, required: bool) -> Optional[str]:
    """The category to store for ``kind``, or None when none is needed. Raises ``SchemaError`` (nothing
    written yet) for a missing required value, a non-string, or a value the kind does not allow."""
    if value is None:
        if required and kind in REQUIRED_KINDS:
            raise SchemaError(_refusal(kind, "required for this kind"))
        return None
    if not isinstance(value, str) or value not in {c.value for c in allowed(kind)}:
        raise SchemaError(_refusal(kind, f"{value!r} is not allowed for this kind"))
    return value if kind in REQUIRED_KINDS else None


def _refusal(kind: str, why: str) -> str:
    example = allowed(kind)[0].value
    return (f"category: {why}. Allowed for {kind}: {_choices(kind)}. If it fits two, in_person wins, then "
            f'money. Example: category="{example}"')


def comment_body(value: str) -> str:
    return f"{MARKER} {value}"


def add_text() -> str:
    """The ``category`` argument text of ``action_item_add``, built from the table."""
    per_kind = "; ".join(f"{kind}: {', '.join(c.value for c in allowed(kind))}" for kind in REQUIRED_KINDS)
    meanings = "; ".join(f"{c.value} = {c.meaning}" for c in CATEGORIES if set(c.kinds) & set(REQUIRED_KINDS))
    fixed = ", ".join(f"{kind} {allowed(kind)[0].value}" for kind in FIXED_KINDS)
    return (f"Required for {per_kind}. The other kinds fix it ({fixed}): omit it or pass that value. "
            f"{meanings}. If it fits two, in_person wins, then money.")


UPDATE_TEXT = ("Optional: the new category of a user_task or other item, written with this re-park. On its "
               "own it is refused (a re-park voids Jack's approval): add the card comment "
               f"`{MARKER} <value>` instead.")
