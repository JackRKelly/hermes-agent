"""Where a NEW card branch starts: ``kanban.worktree_base_refs`` or the checkout's ``HEAD``.

A repository whose root checkout is parked on an old commit (v2: 1,293 commits behind
``origin/dev``) would otherwise start every card on that commit.  The setting maps a repository
checkout path to a git ref; the ref is resolved to a commit here, once, and that sha is used
wherever ``HEAD`` was.  A sha, not the ref name: ``worktree add -b X <path> origin/dev`` would make
X track ``origin/dev`` and change what a plain ``git pull``/``git push`` does in the card's tree.

No ``git fetch``: the dispatcher builds worktrees one at a time and a slow fetch would hold every
other card.  Whatever last refreshed the ref is what a card gets.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Mapping

logger = logging.getLogger(__name__)

SETTING = "worktree_base_refs"
DEFAULT_START = "HEAD"


def _configured_refs() -> Any:
    """The raw setting from the config the dispatcher reads, so a manual ``hermes kanban dispatch``
    from another profile starts cards where the gateway would.  Read on every call: no restart."""
    from hermes_cli.kanban_caps import dispatcher_dispatch_config

    return dispatcher_dispatch_config().section.get(SETTING)


def _ref_for(root: Path, refs: Any) -> str | None:
    """The ref configured for *root*, or ``None`` when it has none.  Raises ``ValueError`` when the
    setting is malformed (not a mapping, or a value that is not a plain ref name)."""
    if refs is None:
        return None
    if not isinstance(refs, Mapping):
        raise ValueError(f"{SETTING} must map a repository path to a git ref")
    from hermes_cli.kanban_db_workspace import _path_key

    here = _path_key(os.path.realpath(root))
    found: str | None = None
    for path, ref in refs.items():
        if not isinstance(path, str) or not isinstance(ref, str) or not ref.strip() or ref.startswith("-"):
            raise ValueError(f"{SETTING} entry {path!r}: {ref!r} is not a git ref")
        if _path_key(os.path.realpath(os.path.expanduser(path))) == here:
            found = ref.strip()
    return found


def start_point(root: Path) -> str:
    """The commit a new card branch in *root* starts from: a sha, or ``HEAD`` when nothing applies.

    Never raises: an unreadable config, a malformed setting or a ref that does not resolve logs one
    warning naming the repository and falls back to ``HEAD``, because a card must still start.
    """
    from hermes_cli.kanban_db_workspace import _git

    ref: str | None = None
    try:
        ref = _ref_for(root, _configured_refs())
        if ref is None:
            return DEFAULT_START
        result = _git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", timeout=30)
        sha = result.stdout.strip()
        if result.returncode or not sha:
            raise ValueError("the ref does not resolve to a commit")
        return sha
    except Exception as exc:  # health: allow BLE001 -- a card must start whatever the setting holds
        logger.warning("kanban.%s for %s (ref %r): %s; starting the new branch from HEAD",
                       SETTING, root, ref, exc)
        return DEFAULT_START
