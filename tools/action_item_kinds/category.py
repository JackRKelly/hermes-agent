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


# Order matters: it is the order of the tool text and of every refusal. The tie-break is stated per
# kind in TIE_BREAK below, not read from this order (for user_task it is in_person, then money).
CATEGORIES: tuple[Category, ...] = (
    Category("in_person", "Jack must be somewhere or touch something",
             ("user_task",)),
    Category("computer", "he does it himself online", ("user_task",)),
    Category("money", "pay, buy, refund, or cancel something with a cost", ("user_task", "other")),
    Category("merge", "a merge he makes himself on GitHub", ("pr_merge", "user_task")),
    Category("linkedin", "a LinkedIn post", ("other",)),
    Category("message", "another external post or message", ("send_email", "send_message", "other")),
    Category("approval", "anything else an agent does after his yes",
             ("other",)),
    Category("decision", "Jack answers questions", ("design_decision",)),
)

# Kinds that name no single category, so the agent must pick one and the tool stores it.
REQUIRED_KINDS = ("user_task", "other")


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


# The tie-break shown in a refusal, only for the kinds where two values can both fit.
TIE_BREAK = {"user_task": " If it fits two, in_person wins, then money.",
             "other": " If it fits two, money wins."}


def _refusal(kind: str, why: str) -> str:
    example = allowed(kind)[0].value
    return (f"category: {why}. Allowed for {kind}: {_choices(kind)}.{TIE_BREAK.get(kind, '')} "
            f'Example: category="{example}"')


def comment_body(value: str) -> str:
    return f"{MARKER} {value}"


def add_text() -> str:
    """The ``category`` argument text of ``action_item_add``, built from the table."""
    required = " and ".join(REQUIRED_KINDS)
    meanings = "; ".join(f"{c.value} = {c.meaning}" for c in CATEGORIES if set(c.kinds) & set(REQUIRED_KINDS))
    return f"Required for {required}; omit it for other kinds. {meanings}. If it fits two, in_person wins, then money."


UPDATE_TEXT = (f"Optional: new category of a user_task or other item. Alone it is refused (a re-park voids "
               f"Jack's approval): add the card comment `{MARKER} <value>` instead.")
