"""Keep a release update from detaching a named branch the release does not contain.

A release update (the stable channel) lands with ``git checkout --detach <release commit>``. The
branch ref itself survives, but the RUNNING code leaves every commit the release lacks. For a
checkout deliberately run on its own line (a fork deploy branch: local patches on top of
upstream) a plain non-interactive ``hermes update --yes`` therefore dropped every local patch
without a word, because the parked-branch guard (``update_cmd._apply_parked_branch_guard``) only
runs on the branch path. This module is that guard for the release path.
"""

from __future__ import annotations

import sys
from contextlib import suppress
from pathlib import Path

from hermes_cli.update_cmd_common import _record_stop


def release_parked_branch_block(git_cmd, cwd: Path, branch: str, current_branch: str, target_ref: str, *,
                                switch_branch: bool) -> str | None:
    """Why a release update must leave *current_branch* where it is, or ``None`` to move as before.

    ``None`` (today's detach) for a detached HEAD, for the update branch itself, when the release
    is HEAD (a held or already-contained release: nothing moves), and for a named branch whose
    every commit the release already contains. Otherwise one of the parked-branch
    guard's reasons: ``"disabled"`` (``updates.auto_switch_parked_branch: false``, which
    ``--switch-branch`` does not lift, exactly like the branch path), ``"unverifiable"``, or
    ``"unmerged:<n>"`` (``--switch-branch`` moves it anyway, once).
    """
    from hermes_cli.update_cmd_git import _git_run, _git_stdout

    if current_branch in (branch, "HEAD"):
        return None
    # A release held at (or already behind) this build resolves to HEAD itself: nothing moves.
    if _git_stdout(git_cmd, ["rev-parse", "HEAD"], cwd) == target_ref:
        return None
    with suppress(Exception):  # a config read failure must never change the safe default
        from hermes_cli.config import load_config
        updates = (load_config() or {}).get("updates", {})
        if isinstance(updates, dict) and not bool(updates.get("auto_switch_parked_branch", True)):
            return "disabled"
    # The same commit-graph count _assess_parked_branch_switch uses: no trees, so a treeless
    # partial clone answers from local objects.
    ahead = _git_run(git_cmd, ["rev-list", "--count", f"{target_ref}..HEAD"], cwd)
    if ahead.returncode != 0 or not ahead.stdout.strip().isdigit():
        return "unverifiable"
    unmerged = int(ahead.stdout.strip())
    if unmerged == 0 or switch_branch:
        return None
    return f"unmerged:{unmerged}"


def _release_label(git_cmd, cwd: Path, target_ref: str) -> str:
    """The release tag naming *target_ref* (fetched just before), else its short sha."""
    from hermes_cli.update_cmd_git import _git_stdout

    tags = _git_stdout(git_cmd, ["tag", "--points-at", target_ref], cwd)
    return (tags or "").split("\n")[0].strip() or target_ref[:10]


def _print_release_skip_warning(cwd: Path, current_branch: str, release: str, reason: str) -> None:
    """The parked-branch guard's LOUD skip block, worded for a release target."""
    from hermes_cli.update_cmd_git import _BAR, _PARKED_SKIP_WHY

    count = reason.partition("unmerged:")[2]
    if count:
        why = (f"'{current_branch}' has {count} commit(s) that {release} does not contain; "
               "detaching onto the release would drop them from the running code")
        fix = (f"    hermes update --switch-branch   # move onto {release} anyway "
               f"(the commits stay on '{current_branch}')")
    else:
        why = _PARKED_SKIP_WHY.get(reason, f"the branch could not be compared with {release}")
        fix = f"    git -C {cwd} checkout --detach {release} && hermes update"
    print(f"\n{_BAR}\n⚠ CODE UPDATE SKIPPED — checkout is parked on '{current_branch}'")
    print(f"  Not moving to release {release}: {why}.")
    print(f"\n  To keep following '{current_branch}', update it yourself (git pull / merge).\n"
          f"  To run the release instead:\n{fix}\n{_BAR}")


def refuse_release_over_parked_branch(git_cmd, branch: str, current_branch: str, target_ref: str, *,
                                      switch_branch: bool, _windows_gateway_resume) -> None:
    """Exit 1 with the code update SKIPPED, before any stash or move, when the release would
    detach a branch it does not contain (see ``release_parked_branch_block``); else return."""
    from hermes_cli.update_cmd import _m
    from hermes_cli.update_cmd_git import _branch_head_suffix

    root = _m().PROJECT_ROOT
    reason = release_parked_branch_block(
        git_cmd, root, branch, current_branch, target_ref, switch_branch=switch_branch)
    if reason is None:
        return
    _print_release_skip_warning(root, current_branch, _release_label(git_cmd, root, target_ref), reason)
    print()
    print(f"⚠ Update finished — code update SKIPPED{_branch_head_suffix(git_cmd, root)}")
    _m()._resume_windows_gateways_after_update(_windows_gateway_resume)
    _record_stop("parked_branch_blocked")
    sys.exit(1)
