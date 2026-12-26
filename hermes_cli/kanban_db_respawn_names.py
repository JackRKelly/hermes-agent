"""Drop the names a launch error quotes before the respawn guard looks for auth/billing words.

``\b`` matches at a hyphen, so a card named ``doc-audit-billing`` would otherwise read as a billing
error on every pass.
"""

from __future__ import annotations

import re
from typing import Optional

# ``\Z``: stored errors are cut at 500 characters, so the command's ending can be missing.
_QUOTED_COMMAND_RE = re.compile(
    r"Command\s+'.*?(?= timed out after| returned non-zero exit status| died with|\Z)", re.DOTALL)
_URL_RE = re.compile(r"\b[a-z][a-z0-9+.\-]*://[^\s'\"]+", re.IGNORECASE)
# Quoted paths may hold spaces; unquoted ones end at whitespace or a quote. A drive letter starts a Windows path.
_QUOTED_PATH_RE = re.compile(r"(['\"])(?:~/|/|[A-Za-z]:[\\/])[^'\"]*\1")
_BARE_PATH_RE = re.compile(r"(?<![\w/.:~\-])(?:~/|/|[A-Za-z]:[\\/])[^\s'\"]+")
_QUOTED_SLASH_TOKEN_RE = re.compile(r"(['\"])[^\s'\"]*/[^\s'\"]*\1")


def _strip_names_from_error(err: str, workspace_path: Optional[str], branch_name: Optional[str]) -> str:
    """Drop quoted commands, this card's path/branch, URLs and paths before the blocker search.

    Provider messages (``{'message': 'quota exceeded'}``) and words that merely contain a slash
    (``billing/quota``) are kept: they are the signal.
    """
    err = _QUOTED_COMMAND_RE.sub(" ", err)
    # Longest first: a worktree path can end in the branch name, and removing the branch first would
    # break the path up so that what is left (``My auth``) can still match.
    for literal in sorted(filter(None, (workspace_path, branch_name)), key=len, reverse=True):
        # Edges keep the card's own name from being cut out of a longer one (``crew/x`` in
        # ``crew/x-billing``); ``/`` stays allowed on both sides so the name still goes inside a longer path or ref.
        err = re.sub(r"(?<![\w.\-])" + re.escape(literal) + r"(?![\w\-]|\.\w)", " ", err)
    for pattern in (_URL_RE, _QUOTED_PATH_RE, _BARE_PATH_RE, _QUOTED_SLASH_TOKEN_RE):
        err = pattern.sub(" ", err)
    return err
