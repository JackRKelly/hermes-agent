"""A quota/auth stamp left by an older run must not park a card whose later runs did not fail on it (#119070).

The rate-limit requeue stamps ``tasks.last_failure_error`` with quota text, and nothing on the handoff,
stale-claim or reclaim paths rewrites it, so ``check_respawn_guard`` must judge the latest ended run's
own error, not the column.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd

QUOTA_STAMP = "pid 31350 exited rate-limited (quota wall) — requeued without counting a failure"


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    kb.init_db()
    return home


def _rate_limited_then_review(conn) -> str:
    """Implementer run 1 hits the quota wall (requeued, stamped); run 2 requests review."""
    tid = kb.create_task(conn, title="rl then review", assignee="builder")
    kb.claim_task(conn, tid)
    rl_run = kb.get_task(conn, tid).current_run_id
    conn.execute(
        "UPDATE task_runs SET outcome='rate_limited', status='rate_limited', ended_at=?, error=? WHERE id=?",
        (int(time.time()) - 1000, QUOTA_STAMP, rl_run),
    )
    conn.execute(
        "UPDATE tasks SET status='ready', current_run_id=NULL, claim_lock=NULL, claim_expires=NULL, "
        "worker_pid=NULL, last_failure_error=? WHERE id=?",
        (QUOTA_STAMP, tid),
    )
    conn.commit()
    kb.claim_task(conn, tid)
    run = kb.get_task(conn, tid).current_run_id
    assert kb.request_review(conn, tid, summary="ready", reviewer="reviewer", expected_run_id=run)
    return tid


def _reviewer_run_ends(conn, tid: str, outcome: str, error: str) -> None:
    """A reviewer run ends after the handoff; ended_at strictly later so it is the latest run."""
    now = int(time.time())
    with kb.write_txn(conn):
        conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, outcome, started_at, ended_at, error) "
            "VALUES (?, 'reviewer', ?, ?, ?, ?, ?)",
            (tid, outcome, outcome, now, now + 5, error),
        )


def test_review_handoff_after_rate_limited_run_spawns_the_reviewer(kanban_home):
    with kbc.connect() as conn:
        tid = _rate_limited_then_review(conn)
        task = kb.get_task(conn, tid)
        # Preconditions: the card sits in review with the old quota stamp still on it.
        assert (task.status, task.assignee) == ("review", "reviewer")
        assert task.last_failure_error == QUOTA_STAMP
        assert kbd.check_respawn_guard(conn, tid, lane="review") is None


@pytest.mark.parametrize("outcome,error", [
    # The texts ``release_stale_claims`` and ``reconcile_orphaned_running`` write; neither touches the column.
    ("stale", "no heartbeat ever after 4000s running"),
    ("reclaimed", "orphaned running card (broken claim bookkeeping)"),
])
def test_unrelated_failure_after_the_handoff_does_not_revive_the_stale_stamp(kanban_home, outcome, error):
    with kbc.connect() as conn:
        tid = _rate_limited_then_review(conn)
        _reviewer_run_ends(conn, tid, outcome, error)
        task = kb.get_task(conn, tid)
        assert task is not None and task.last_failure_error == QUOTA_STAMP
        assert kbd.check_respawn_guard(conn, tid, lane="review") is None


def test_quota_failure_after_the_handoff_still_guards(kanban_home):
    """A latest run that itself failed on quota keeps the blocker: the error is its own diagnosis."""
    with kbc.connect() as conn:
        tid = _rate_limited_then_review(conn)
        quota = "provider returned 429: quota exceeded"
        _reviewer_run_ends(conn, tid, "timed_out", quota)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET last_failure_error=? WHERE id=?", (quota, tid))
        assert kbd.check_respawn_guard(conn, tid, lane="review") == "blocker_auth"


# --- names a launch error quotes must not read as auth/billing -----------------------------------

V2 = "/Users/jack/Code/Cybership/v2"
BILLING_WT = f"{V2}/.worktrees/doc-audit-billing"
T54601459 = (
    f"workspace: Command '['git', '-C', '{V2}', 'worktree', 'add', '{BILLING_WT}', "
    "'crew/doc-audit-billing']' timed out after 60 seconds"
)
# Stored errors are cut at 500 characters: the slash-free word sits early and the command has no ending.
LONG_CMD = ("workspace: Command 'x-billing', " + ", ".join(f"'--opt-{i}'" for i in range(60)))[:500]
WIN = r"C:\Users\jack\Code\v2\.worktrees\x-billing"
MY_CODE = "/Users/jack/My Code/v2/.worktrees/x-billing"
MY_AUTH = "/Users/jack/My auth/.worktrees/wt"


def _guard_after_spawn_failure(conn, error, *, lane="ready", workspace=BILLING_WT, branch="crew/doc-audit-billing"):
    """Real ended ``spawn_failed`` run on a worktree card; returns the guard verdict."""
    tid = kb.create_task(
        conn, title="launch", assignee="builder", workspace_kind="worktree",
        workspace_path=workspace, branch_name=branch,
    )
    kb.claim_task(conn, tid)
    run = kb.get_task(conn, tid).current_run_id
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE task_runs SET outcome='spawn_failed', status='spawn_failed', ended_at=?, error=? WHERE id=?",
            (int(time.time()) - 5, error, run),
        )
        conn.execute(
            "UPDATE tasks SET status=?, current_run_id=NULL, claim_lock=NULL, claim_expires=NULL, "
            "worker_pid=NULL, last_failure_error=? WHERE id=?",
            ("review" if lane == "review" else "ready", error, tid),
        )
    return kbd.check_respawn_guard(conn, tid, lane=lane)


@pytest.mark.parametrize("lane", ["review", "ready"])
def test_quoted_launch_command_with_billing_branch_is_not_a_blocker(kanban_home, lane):
    with kbc.connect() as conn:
        assert _guard_after_spawn_failure(conn, T54601459, lane=lane) is None


@pytest.mark.parametrize("name,error,workspace,branch", [
    ("cannot_reuse", f"Cannot reuse worktree {V2}/.worktrees/x-billing: not a git checkout",
     f"{V2}/.worktrees/x-billing", "crew/x-billing"),
    ("git_add_failed",
     f"git worktree add failed for {V2}/.worktrees/x-billing on branch crew/x-billing: Preparing worktree "
     f"(checking out 'crew/x-billing')\nfatal: 'crew/x-billing' is already used by worktree at "
     f"'{V2}/.worktrees/other-auth'", f"{V2}/.worktrees/x-billing", "crew/x-billing"),
    ("cut_at_500", LONG_CMD, f"{V2}/.worktrees/y", "crew/y"),
    ("own_branch_in_longer_branch", "fatal: a branch named 'crew/doc-audit-billing' already exists",
     f"{V2}/.worktrees/doc-audit", "crew/doc-audit"),
    ("own_path_in_longer_path", f"Cannot reuse worktree {V2}/.worktrees/doc-audit-billing: gone",
     f"{V2}/.worktrees/doc-audit", "crew/doc-audit"),
    ("text_before_own_branch", "fatal: 'billing-crew/doc' already exists", f"{V2}/.worktrees/doc", "crew/doc"),
    ("windows_quoted_backslash", f"fatal: '{WIN}' is a worktree", f"{V2}/.worktrees/y", "crew/y"),
    ("windows_quoted_space", "fatal: 'C:/My Code/v2/.worktrees/x-billing' is a worktree", f"{V2}/.worktrees/y", "crew/y"),
    ("windows_bare_slash", "Cannot reuse worktree C:/Code/v2/.worktrees/x-billing: gone", f"{V2}/.worktrees/y", "crew/y"),
    ("windows_bare_backslash", f"Cannot reuse worktree {WIN}: gone", f"{V2}/.worktrees/y", "crew/y"),
    ("own_path_inside_longer_path", f"Unable to create {MY_CODE}/.git/index.lock", MY_CODE, "crew/y"),
    ("own_branch_inside_ref", "cannot lock ref refs/heads/crew/x-billing: exists", f"{V2}/.worktrees/y", "crew/x-billing"),
    ("branch_ending_path_keeps_whole_path", f"Cannot reuse worktree {MY_AUTH}: gone", MY_AUTH, "wt"),
    ("slash_free_branch", "git worktree add failed on branch wt-billing: exists", f"{V2}/.worktrees/y", "wt-billing"),
    ("path_with_space", "Cannot reuse worktree /Users/jack/My Code/v2/.worktrees/x-billing: gone",
     "/Users/jack/My Code/v2/.worktrees/x-billing", "crew/y"),
    ("other_cards_quoted_path", "fatal: '/Users/jack/My Code/.worktrees/z-auth' is a worktree",
     f"{V2}/.worktrees/y", "crew/y"),
])
def test_names_in_launch_errors_are_not_blockers(kanban_home, name, error, workspace, branch):
    with kbc.connect() as conn:
        assert _guard_after_spawn_failure(conn, error, workspace=workspace, branch=branch) is None


@pytest.mark.parametrize("error", [
    "provider authentication failed",
    "provider returned 429: quota exceeded",
    "billing/quota error",
    "provider error {'message': 'quota exceeded', 'code': 'x'}",
    "provider error {'code': 'insufficient-quota'}",
    'provider error {"error": {"message": "request failed with 403"}}',
    f"git worktree add failed for {V2}/.worktrees/x on branch crew/x: "
    "fatal: Authentication failed for 'https://github.com/o/r.git/'",
    T54601459 + ": fatal: Authentication failed",
])
def test_real_auth_and_quota_errors_still_block(kanban_home, error):
    with kbc.connect() as conn:
        assert _guard_after_spawn_failure(conn, error, workspace=f"{V2}/.worktrees/x", branch="crew/x") == "blocker_auth"


def test_cut_at_500_test_text_is_what_the_guard_stores():
    assert len(LONG_CMD) == 500 and "x-billing" in LONG_CMD
