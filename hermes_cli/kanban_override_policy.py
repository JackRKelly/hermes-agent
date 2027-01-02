"""Optional policy on which provider/model a Kanban card override may select.

Why: a per-card ``model_override``/``provider_override`` outlives a handoff, so a
builder card pinned to a non-Claude model reached its reviewer and the dispatcher
spawned the reviewer on it. The policy lives in the ROOT home ``config.yaml``
(shared by every profile, like the board) and is DEFAULT OFF: with no
``kanban.override_policy`` block nothing is refused (upstream behaviour).

.. code-block:: yaml

    kanban:
      override_policy:
        allowed_providers: [claude-subscription-directsdk-experimental]  # any model
        per_assignee:                       # optional, config-only: exact provider -> model pairs
          some-profile: {some-provider: some-model}

Claude only by default, for EVERY assignee (builders included): nothing in code
exempts a pool. With ``per_assignee`` empty or absent every assignee is refused any
non-Claude override; which pairs (if any) are listed is a config decision. A pair
belongs to ITS assignee only: it is checked against the NEW assignee on every
handoff, so it never travels with the card.

One function, :func:`check_override`, is the single decision point; the create,
set-model, every handoff/reassign writer and dispatch all call it.

A model-only override (no provider) keeps the assignee profile's own provider, so
it cannot switch vendor and is allowed.

Fail closed: a block that exists but is malformed refuses every override whose
provider is not a Claude provider (and logs once).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    import sqlite3

_log = logging.getLogger(__name__)

# Providers that stay allowed when the policy block is malformed.
_CLAUDE_PREFIX = "claude"

# Malformed-policy message already logged by this process (log once, not per tick).
_logged_malformed: set[str] = set()


@dataclass(frozen=True)
class OverridePolicy:
    """Parsed ``kanban.override_policy``. ``malformed`` means fail closed."""

    allowed_providers: frozenset[str] = frozenset()
    # assignee -> {provider -> model}, all lowercased (matching is case-insensitive).
    per_assignee: dict[str, dict[str, str]] = field(default_factory=dict)
    malformed: bool = False


class OverrideRefused(ValueError):
    """The (assignee, provider, model) override is not allowed by the policy."""


def _norm(value: Any) -> str:
    return str(value).strip().lower()


def load_policy() -> Optional[OverridePolicy]:
    """Return the policy from the root ``config.yaml``; ``None`` when unset (default off)."""
    from hermes_cli.config_backend import ConfigBackendUnavailable, config_exists
    from hermes_cli.config_effective import load_user_config_effective
    from hermes_constants import get_default_hermes_root
    from ruamel.yaml import YAMLError

    path = get_default_hermes_root() / "config.yaml"
    try:
        # Same read as the dispatcher's caps (kanban_caps._read_dispatch_doc): the backend, managed
        # overlay and ${VAR} expansion the gateway applies; no PyYAML (not a declared dependency).
        raw = load_user_config_effective(path, fail_closed=True) if config_exists(path) else None
    # Exactly what the read raises: I/O (OSError), bad bytes (UnicodeDecodeError is a ValueError), a
    # ruamel parse error, an invalid-config RuntimeError, or the SystemExit-based unavailable backend.
    except (OSError, ValueError, RuntimeError, YAMLError, ConfigBackendUnavailable) as exc:
        return _malformed(f"cannot read {path}: {' '.join(str(exc).split()) or type(exc).__name__}")
    kanban = raw.get("kanban") if isinstance(raw, dict) else None
    if not isinstance(kanban, dict) or "override_policy" not in kanban:
        return None
    block = kanban["override_policy"]
    if not isinstance(block, dict):
        return _malformed("kanban.override_policy must be a mapping")
    allowed = block.get("allowed_providers", [])
    if not isinstance(allowed, list) or not all(isinstance(p, str) and p.strip() for p in allowed):
        return _malformed("allowed_providers must be a list of provider names")
    per = block.get("per_assignee") or {}
    if not isinstance(per, dict):
        return _malformed("per_assignee must be a mapping")
    parsed: dict[str, dict[str, str]] = {}
    for assignee, pairs in per.items():
        if not isinstance(pairs, dict) or not all(
            isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip() for k, v in pairs.items()
        ):
            return _malformed(f"per_assignee[{assignee!r}] must map provider -> model")
        parsed[_norm(assignee)] = {_norm(k): _norm(v) for k, v in pairs.items()}
    return OverridePolicy(frozenset(_norm(p) for p in allowed), parsed)


def _malformed(why: str) -> OverridePolicy:
    if why not in _logged_malformed:
        _logged_malformed.add(why)
        _log.error("kanban override policy malformed (%s); refusing every non-Claude override", why)
    return OverridePolicy(malformed=True)


def _allowed_text(policy: OverridePolicy, assignee: str) -> str:
    if policy.malformed:
        return "policy is malformed: only Claude providers are allowed"
    pairs = [f"{p}:{m}" for p, m in sorted(policy.per_assignee.get(assignee, {}).items())]
    return (f"providers {sorted(policy.allowed_providers)} (any model); "
            f"exact pairs for {assignee or 'this assignee'}: {pairs or 'none'}")


def check_override(
    assignee: Optional[str], model: Optional[str], provider: Optional[str],
    policy: Optional[OverridePolicy] = None,
) -> Optional[str]:
    """Return ``None`` when the override is allowed, else a message naming the allowed pairs.

    ``policy`` defaults to the root config's; pass it to avoid a re-read in a loop.
    """
    if not model or not provider:
        return None  # no override, or model-only (stays on the profile's provider)
    policy = policy if policy is not None else load_policy()
    if policy is None:
        return None
    who, prov = _norm(assignee or ""), _norm(provider)
    if policy.malformed:
        if prov.startswith(_CLAUDE_PREFIX):
            return None
    elif prov in policy.allowed_providers or policy.per_assignee.get(who, {}).get(prov) == _norm(model):
        return None
    return (f"model override {provider}:{model} is not allowed for assignee "
            f"{assignee or '(unassigned)'}: allowed {_allowed_text(policy, who)}")


def require_override(assignee: Optional[str], model: Optional[str], provider: Optional[str]) -> None:
    """Raise :class:`OverrideRefused` when :func:`check_override` refuses."""
    reason = check_override(assignee, model, provider)
    if reason:
        raise OverrideRefused(reason)


def drop_stale_override(
    conn: sqlite3.Connection, task_id: str, assignee: Optional[str], *, source: str = "reassign",
) -> bool:
    """Clear the card's override and record ``model_override_refused`` when the policy
    refuses it for ``assignee``. Caller holds the write txn. Returns True when cleared."""
    from hermes_cli import kanban_db as _kb  # late: kanban_db imports this module at top

    row = conn.execute(
        "SELECT model_override, provider_override FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    if not row or not row["model_override"]:
        return False
    if check_override(assignee, row["model_override"], row["provider_override"]) is None:
        return False
    conn.execute("UPDATE tasks SET model_override = NULL, provider_override = NULL WHERE id = ?", (task_id,))
    _kb._append_event(conn, task_id, "model_override_refused", {
        "assignee": assignee, "provider": row["provider_override"],
        "model": row["model_override"], "source": source,
    })
    return True


def backstop_override(conn: sqlite3.Connection, task_id: str, assignee: Optional[str]) -> bool:
    """Clear refused overrides with their event. False stops this attempt if pause won the race."""
    from hermes_cli import kanban_db as _kb

    if conn.execute(
        "SELECT 1 FROM tasks WHERE id = ? AND model_override IS NOT NULL", (task_id,)
    ).fetchone():
        with _kb.write_txn(conn):
            from hermes_cli.kanban_pause import allowed
            if not allowed(conn, task_id):
                return False
            drop_stale_override(conn, task_id, assignee, source="dispatch")
    return True


def assign_default(conn: sqlite3.Connection, task_id: str, assignee: str) -> None:
    """Set ``kanban.default_assignee`` on a still-unassigned row; when it took, drop an override
    the policy refuses for that assignee (same txn as the caller)."""
    cur = conn.execute(
        "UPDATE tasks SET assignee = ? WHERE id = ? AND (assignee IS NULL OR assignee = '')",
        (assignee, task_id),
    )
    if cur.rowcount == 1:
        drop_stale_override(conn, task_id, assignee, source="default_assignee")


def validate_model_override(model: Optional[str], provider: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Strip both; a provider without a model is rejected (a bare ``--provider``
    would re-resolve the profile's model against another backend — exactly
    the mismatch the override exists to kill)."""
    model = (model or "").strip() or None
    provider = (provider or "").strip() or None
    if provider and not model:
        raise ValueError("provider_override requires a model_override")
    return model, provider


def require_task_override(
    conn: sqlite3.Connection, task_id: str, model: Optional[str], provider: Optional[str],
) -> None:
    """:func:`require_override` against the card's current assignee (set-model path)."""
    row = conn.execute("SELECT assignee FROM tasks WHERE id = ?", (task_id,)).fetchone()
    require_override(row["assignee"] if row else None, model, provider)
