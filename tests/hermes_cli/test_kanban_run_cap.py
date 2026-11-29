"""Run cap: the dispatcher parks a card that keeps burning real runs (2026-11-28 usage cut).

``check_respawn_guard`` returns ``"run_cap"`` when a card ran ``HERMES_KANBAN_MAX_RUNS_PER_DAY``
(12) real runs in 24 h or ``HERMES_KANBAN_MAX_RUNS_PER_CARD`` (40) since its newest
``run_cap_reset`` event; quota bounces, spawn refusals and reclaims never count, and 0 turns a cap
off. A dispatch pass on a capped ready card parks it ``needs_input`` with a ``[run-cap]`` reason
instead of skipping it silently every tick.
"""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path

import pytest

from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_run_cap as kbrc
from hermes_cli import kanban_transfer as kbt

DAY = 86400
PER_DAY_ENV = "HERMES_KANBAN_MAX_RUNS_PER_DAY"
PER_CARD_ENV = "HERMES_KANBAN_MAX_RUNS_PER_CARD"


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    # The caps under test are the defaults unless a test sets them; the worker env must not leak in.
    for key in (PER_DAY_ENV, PER_CARD_ENV, "HERMES_KANBAN_TASK", DELEGATED_CHILD_ENV_MARKER):
        monkeypatch.delenv(key, raising=False)
    kb.init_db()
    return home


@pytest.fixture
def conn(kanban_home):
    with kbc.connect() as c:
        yield c


def _card(conn) -> str:
    return kb.create_task(conn, title="loops", assignee="builder")


def _runs(conn, tid: str, n: int, *, ago: int = 60, outcome: str | None = "crashed",
          summary: str | None = None) -> None:
    """``n`` runs started ``ago`` seconds back (``outcome None`` = still running)."""
    now = int(time.time())
    with kb.write_txn(conn):
        for i in range(n):
            started = now - ago - i
            conn.execute(
                "INSERT INTO task_runs (task_id, profile, status, outcome, summary, started_at, ended_at) "
                "VALUES (?, 'builder', ?, ?, ?, ?, ?)",
                (tid, outcome or "running", outcome, summary, started, None if outcome is None else started + 1),
            )


def _reset(conn, tid: str, ago: int = 0, *, as_text: bool = False) -> None:
    """A ``run_cap_reset`` event; ``as_text`` stores an ISO-8601 stamp, which the INTEGER-affinity
    column keeps as TEXT (it is not numeric) — the form a hand-written reset could take."""
    at = int(time.time()) - ago
    with kb.write_txn(conn):
        conn.execute("INSERT INTO task_events (task_id, kind, created_at) VALUES (?, 'run_cap_reset', ?)",
                     (tid, datetime.fromtimestamp(at).isoformat() if as_text else at))


def _guard(conn, tid: str):
    return kbd.check_respawn_guard(conn, tid, lane="ready")


# ---- per-day cap -------------------------------------------------------------------------------


def test_eleven_runs_in_a_day_do_not_guard(conn):
    tid = _card(conn)
    _runs(conn, tid, 11)
    assert _guard(conn, tid) is None


def test_twelve_runs_in_a_day_hit_the_cap(conn):
    tid = _card(conn)
    _runs(conn, tid, 12)
    assert _guard(conn, tid) == "run_cap"


def test_runs_older_than_a_day_do_not_count_toward_the_daily_cap(conn):
    tid = _card(conn)
    _runs(conn, tid, 11)
    _runs(conn, tid, 20, ago=DAY + 600)
    assert _guard(conn, tid) is None


# ---- per-card cap and its reset ----------------------------------------------------------------


def test_forty_runs_spread_beyond_a_day_hit_the_card_cap(conn):
    tid = _card(conn)
    _runs(conn, tid, 5)
    _runs(conn, tid, 35, ago=3 * DAY)
    assert _guard(conn, tid) == "run_cap"


def test_thirty_nine_runs_spread_beyond_a_day_do_not_guard(conn):
    tid = _card(conn)
    _runs(conn, tid, 4)
    _runs(conn, tid, 35, ago=3 * DAY)
    assert _guard(conn, tid) is None


def test_a_reset_newer_than_the_runs_lifts_the_card_cap(conn):
    tid = _card(conn)
    _runs(conn, tid, 40, ago=3 * DAY)
    _reset(conn, tid, ago=2 * DAY)
    assert _guard(conn, tid) is None


def test_a_reset_written_as_text_lifts_the_card_cap(conn):
    """A hand-written ISO-8601 reset is stored as TEXT (not integer-convertible) and still parses."""
    tid = _card(conn)
    _runs(conn, tid, 40, ago=3 * DAY)
    _reset(conn, tid, ago=2 * DAY, as_text=True)
    assert _guard(conn, tid) is None


def test_runs_after_the_reset_count_again(conn):
    tid = _card(conn)
    _runs(conn, tid, 40, ago=5 * DAY)
    _reset(conn, tid, ago=4 * DAY)
    _runs(conn, tid, 40, ago=2 * DAY)
    assert _guard(conn, tid) == "run_cap"


def test_the_newest_reset_wins(conn):
    tid = _card(conn)
    _reset(conn, tid, ago=6 * DAY)
    _runs(conn, tid, 40, ago=3 * DAY)
    _reset(conn, tid, ago=2 * DAY)
    assert _guard(conn, tid) is None
    # An older reset written after the newer one does not move the count back.
    _reset(conn, tid, ago=7 * DAY)
    assert _guard(conn, tid) is None


# ---- which runs count --------------------------------------------------------------------------


@pytest.mark.parametrize("outcome", ["rate_limited", "spawn_failed", "reclaimed"])
def test_uncounted_outcomes_never_trip_either_cap(conn, outcome):
    tid = _card(conn)
    _runs(conn, tid, 50, outcome=outcome)
    _runs(conn, tid, 50, ago=3 * DAY, outcome=outcome)
    assert not kbrc.hit(conn, tid, int(time.time()))
    # Behind a real (crashed) run as the latest, the guard reaches the cap check and still passes.
    _runs(conn, tid, 1, ago=1)
    assert _guard(conn, tid) is None


def test_a_running_run_counts(conn):
    tid = _card(conn)
    _runs(conn, tid, 11)
    _runs(conn, tid, 1, ago=1, outcome=None)
    assert _guard(conn, tid) == "run_cap"


# ---- env overrides -----------------------------------------------------------------------------


def test_per_day_env_changes_the_threshold(conn, monkeypatch):
    tid = _card(conn)
    _runs(conn, tid, 3)
    monkeypatch.setenv(PER_DAY_ENV, "3")
    assert _guard(conn, tid) == "run_cap"
    monkeypatch.setenv(PER_DAY_ENV, "4")
    assert _guard(conn, tid) is None


def test_per_card_env_changes_the_threshold(conn, monkeypatch):
    tid = _card(conn)
    _runs(conn, tid, 5, ago=3 * DAY)
    monkeypatch.setenv(PER_CARD_ENV, "5")
    assert _guard(conn, tid) == "run_cap"
    monkeypatch.setenv(PER_CARD_ENV, "6")
    assert _guard(conn, tid) is None


def test_zero_turns_the_daily_cap_off(conn, monkeypatch):
    tid = _card(conn)
    _runs(conn, tid, 30)
    monkeypatch.setenv(PER_DAY_ENV, "0")
    monkeypatch.setenv(PER_CARD_ENV, "100")
    assert _guard(conn, tid) is None


def test_zero_turns_the_card_cap_off(conn, monkeypatch):
    tid = _card(conn)
    _runs(conn, tid, 60, ago=3 * DAY)
    monkeypatch.setenv(PER_CARD_ENV, "0")
    assert _guard(conn, tid) is None
    # The daily cap still applies on its own.
    _runs(conn, tid, 12)
    assert _guard(conn, tid) == "run_cap"


def test_both_zero_never_caps(conn, monkeypatch):
    tid = _card(conn)
    _runs(conn, tid, 30)
    _runs(conn, tid, 60, ago=3 * DAY)
    monkeypatch.setenv(PER_DAY_ENV, "0")
    monkeypatch.setenv(PER_CARD_ENV, "0")
    assert _guard(conn, tid) is None


# ---- the dispatcher parks a capped card --------------------------------------------------------


@pytest.fixture
def spawns():
    return []


@pytest.fixture
def spawn_fn(spawns):
    def fake_spawn(task, workspace, board=None):
        spawns.append(task.id)
    return fake_spawn


def test_dispatch_parks_a_capped_card_needs_input(conn, all_assignees_spawnable, spawns, spawn_fn):
    tid = _card(conn)
    _runs(conn, tid, 12)
    res = kbd.dispatch_once(conn, spawn_fn=spawn_fn)
    assert (tid, "run_cap") in res.respawn_guarded
    assert spawns == []
    task = kb.get_task(conn, tid)
    assert (task.status, task.block_kind) == ("blocked", "needs_input")
    events = kb.list_events(conn, tid)
    assert {"reason": "run_cap"} in [e.payload for e in events if e.kind == "respawn_guarded"]
    reason = [e.payload for e in events if e.kind == "blocked"][-1]["reason"]
    assert reason.startswith("[run-cap]") and tid in reason


def test_dry_run_neither_blocks_nor_writes(conn, all_assignees_spawnable, spawns, spawn_fn):
    tid = _card(conn)
    _runs(conn, tid, 12)
    before = len(kb.list_events(conn, tid))
    res = kbd.dispatch_once(conn, spawn_fn=spawn_fn, dry_run=True)
    assert (tid, "run_cap") in res.respawn_guarded
    assert spawns == []
    assert kb.get_task(conn, tid).status == "ready"
    assert len(kb.list_events(conn, tid)) == before


def test_an_uncapped_card_still_spawns(conn, all_assignees_spawnable, spawns, spawn_fn):
    tid = _card(conn)
    _runs(conn, tid, 11)
    kbd.dispatch_once(conn, spawn_fn=spawn_fn)
    assert spawns == [tid]


# ---- a reset lifts both caps, and the cap's own parks never count (t_11005df1, Nov 28) ---------
# The card ran 78 runs in 24 h; after an operator's ``run_cap_reset`` it was parked again ten
# minutes later because the daily count ignored the reset and each park's own run row counted.

CAP_PARK = "[run-cap] Too many runs without finishing"


def test_a_reset_lifts_the_daily_cap(conn):
    tid = _card(conn)
    _runs(conn, tid, 12, ago=3600)
    assert _guard(conn, tid) == "run_cap"
    _reset(conn, tid, ago=60)
    assert _guard(conn, tid) is None
    # Runs after the reset count toward the daily cap again.
    _runs(conn, tid, 12, ago=1)
    assert _guard(conn, tid) == "run_cap"


def test_the_caps_own_park_runs_do_not_count(conn):
    tid = _card(conn)
    _runs(conn, tid, 50, outcome="blocked", summary=f"{CAP_PARK} (12 in 24 h or 40 total).")
    assert not kbrc.hit(conn, tid, int(time.time()))


def test_other_blocked_runs_still_count(conn):
    tid = _card(conn)
    _runs(conn, tid, 12, outcome="blocked", summary="[captain:scope] needs a decision")
    assert _guard(conn, tid) == "run_cap"


def test_a_claimed_runs_block_reason_quoting_the_marker_still_counts(conn):
    """A real run ended by ``block_task`` keeps its claim lock (``_end_run``), so only the cap's
    synthesized rows are skippable: a worker whose block reason merely quotes an earlier
    ``[run-cap]`` park still spends a run (steer on t_358cd3ff)."""
    tid = _card(conn)
    _runs(conn, tid, 11)
    run = kb.claim_task(conn, tid)
    assert run is not None
    assert kb.block_task(conn, tid, kind="needs_input", expected_run_id=run.current_run_id,
                         reason=f"still looping after the {CAP_PARK} park")
    assert kb.unblock_task(conn, tid)
    # 11 crashed runs plus the claimed-and-blocked one: the cap is hit at 12, not floated by the quote.
    assert _guard(conn, tid) == "run_cap"


def test_reset_and_unblock_let_a_parked_card_run_again(conn, all_assignees_spawnable, spawns, spawn_fn):
    tid = _card(conn)
    _runs(conn, tid, 12, ago=3600)
    kbd.dispatch_once(conn, spawn_fn=spawn_fn)
    assert kb.get_task(conn, tid).status == "blocked"
    _reset(conn, tid, as_text=True)
    assert kb.unblock_task(conn, tid)
    kbd.dispatch_once(conn, spawn_fn=spawn_fn)
    assert spawns == [tid]


def test_park_rows_do_not_keep_a_card_under_the_cap_parked(conn, all_assignees_spawnable, spawns, spawn_fn):
    """Each park adds a ``blocked`` run row; only the real runs decide, so 11 real runs plus a park run again."""
    tid = _card(conn)
    _runs(conn, tid, 12, ago=3600)
    kbd.dispatch_once(conn, spawn_fn=spawn_fn)
    # Drop one real run: the card is now one under the cap, with its park row on top.
    with kb.write_txn(conn):
        conn.execute("DELETE FROM task_runs WHERE id = (SELECT MIN(id) FROM task_runs WHERE task_id = ? "
                     "AND outcome = 'crashed')", (tid,))
    assert kb.unblock_task(conn, tid)
    kbd.dispatch_once(conn, spawn_fn=spawn_fn)
    assert spawns == [tid]


def test_the_autopilots_retagged_park_row_does_not_count(conn, all_assignees_spawnable, spawns, spawn_fn):
    """The autopilot's untagged pass re-parks an owner-less ``[run-cap]`` park as
    ``[captain:untagged] <reason>`` (unblock + block), which books a second zero-length blocked run.
    Neither row may count, or a card one real run under the cap stays capped forever."""
    tid = _card(conn)
    _runs(conn, tid, 12, ago=3600)
    kbd.dispatch_once(conn, spawn_fn=spawn_fn)
    original = [e.payload["reason"] for e in kb.list_events(conn, tid) if e.kind == "blocked"][-1]
    assert original.startswith(CAP_PARK)
    # What kanban_autopilot._reroute_to_captain does to an owner-less needs_input park.
    assert kb.unblock_task(conn, tid)
    assert kb.block_task(conn, tid, kind="needs_input", actor="autopilot",
                         reason=f"[captain:untagged] {original}")
    # Drop one real run: 11 real runs plus the plain and the re-tagged park row.
    with kb.write_txn(conn):
        conn.execute("DELETE FROM task_runs WHERE id = (SELECT MIN(id) FROM task_runs WHERE task_id = ? "
                     "AND outcome = 'crashed')", (tid,))
    summaries = [r[0] for r in conn.execute(
        "SELECT summary FROM task_runs WHERE task_id = ? AND outcome = 'blocked'", (tid,))]
    assert any(s.startswith("[run-cap]") for s in summaries)
    assert any(s.startswith("[captain:untagged] [run-cap]") for s in summaries)
    assert not kbrc.hit(conn, tid, int(time.time()))


def test_a_board_import_keeps_real_quoting_runs_counted(conn, tmp_path):
    """A board import scrubs every run's ``claim_lock`` off (``kanban_transfer``), so on the imported
    board the lock alone cannot tell the cap's synthesized park rows from real ones; the ``claimed``
    event each real run booked survives the import (review on t_358cd3ff)."""
    tid = _card(conn)
    _runs(conn, tid, 11)
    run = kb.claim_task(conn, tid)
    assert run is not None
    assert kb.block_task(conn, tid, kind="needs_input", expected_run_id=run.current_run_id,
                         reason=f"still looping after the {CAP_PARK} park")
    assert kb.unblock_task(conn, tid)
    assert _guard(conn, tid) == "run_cap"

    archive = tmp_path / "board.tar.gz"
    kbt.export_board(None, str(archive))
    kbt.import_board(str(archive), slug="imported")

    with kbc.connect_closing(board="imported") as imported:
        # The scrub nulled the blocked run's lock; only its claimed event still counts it.
        assert imported.execute("SELECT COUNT(*) FROM task_runs WHERE task_id = ? "
                                "AND claim_lock IS NOT NULL", (tid,)).fetchone()[0] == 0
        assert kbrc.hit(imported, tid, int(time.time()))
        assert _guard(imported, tid) == "run_cap"


# ---- the review lane: a capped review card is parked too (t_358cd3ff, Nov 29) --------------------


def _review_card(conn) -> str:
    """A queue-position review card as the review lane sees it: claimed, then handed to review."""
    tid = kb.create_task(conn, title="review me", assignee="builder")
    impl = kb.claim_task(conn, tid)
    assert impl is not None
    assert kb.request_review(conn, tid, summary="ready", reviewer="reviewer",
                             expected_run_id=impl.current_run_id)
    assert kb.get_task(conn, tid).status == "review"
    return tid


def _at_the_daily_cap(conn, tid: str) -> None:
    """Top the card's real runs up to exactly 12 in 24 h (the claim handoff run counts as one)."""
    runs = conn.execute("SELECT COUNT(*) FROM task_runs WHERE task_id = ?", (tid,)).fetchone()[0]
    assert 1 <= runs <= 12
    _runs(conn, tid, 12 - runs)


def test_only_the_run_cap_park_moves_a_review_card(conn):
    """``block_task`` keeps the public guard at running/ready: the dashboard PATCH, ``hermes kanban
    block``, the tool and the Action Items park must keep refusing ``review -> blocked`` exactly as
    the manual-move table says (tests/plugins/test_kanban_workflow_matrix.py re-measures the live
    API), while ``record_guarded``'s run-cap park passes ``allow_review``."""
    tid = _review_card(conn)
    assert kb.block_task(conn, tid, kind="needs_input", reason="not the dispatcher's park") is False
    task = kb.get_task(conn, tid)
    assert task is not None and task.status == "review"


def test_a_capped_review_card_is_parked_not_silently_skipped(conn, all_assignees_spawnable, spawns, spawn_fn):
    """The run-cap park (``allow_review``) moves a review card: the cap parks it needs_input for
    Jack instead of recording a ``respawn_guarded`` event every tick while no reviewer spawns
    (t_78892195)."""
    tid = _review_card(conn)
    _at_the_daily_cap(conn, tid)
    res = kbd.dispatch_once(conn, spawn_fn=spawn_fn)
    assert (tid, "run_cap") in res.respawn_guarded
    assert spawns == []
    task = kb.get_task(conn, tid)
    assert (task.status, task.block_kind) == ("blocked", "needs_input")
    reason = [e.payload["reason"] for e in kb.list_events(conn, tid) if e.kind == "blocked"][-1]
    assert reason.startswith("[run-cap]") and tid in reason


def test_a_parked_review_card_unblocks_back_to_review(conn, all_assignees_spawnable, spawns, spawn_fn):
    """The park keeps the review lane as the source phase, so an unblock resumes the review."""
    tid = _review_card(conn)
    _at_the_daily_cap(conn, tid)
    kbd.dispatch_once(conn, spawn_fn=spawn_fn)
    assert kb.get_task(conn, tid).status == "blocked"
    assert kb.unblock_task(conn, tid)
    assert kb.get_task(conn, tid).status == "review"
