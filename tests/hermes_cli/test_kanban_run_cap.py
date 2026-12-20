"""Run cap: the dispatcher parks a card that keeps burning claimed runs (2026-11-28 usage cut).

``check_respawn_guard`` returns ``"run_cap"`` when a card ran ``HERMES_KANBAN_MAX_RUNS_PER_DAY``
(12) claimed runs in 24 h or ``HERMES_KANBAN_MAX_RUNS_PER_CARD`` (40) since its newest
``run_cap_reset`` event; 0 turns a cap off. Only claimed runs count: a run with a claim lock or a
``claimed`` event, minus infrastructure outcomes. Only the daily cap skips review progress,
completions and the first six consecutive renewals of the same wait. A dispatch
pass on a capped ready card parks it ``needs_input`` with a reason starting ``[captain:run-cap]``
(``kbrc.TAG``) instead of skipping it silently every tick.
"""

from __future__ import annotations

import csv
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
          summary: str | None = None, claimed: bool = True) -> None:
    """``n`` runs started ``ago`` seconds back (``outcome None`` = still running). A claimed run
    carries the claim lock and the ``claimed`` event a worker's claim leaves (``_claim_and_open_run``);
    ``claimed=False`` writes the lock-less, event-less row a transition synthesizes
    (``_synthesize_ended_run``)."""
    now = int(time.time())
    with kb.write_txn(conn):
        for i in range(n):
            started = now - ago - i
            lock = f"test-host:{started}" if claimed else None
            run_id = conn.execute(
                "INSERT INTO task_runs (task_id, profile, status, outcome, summary, claim_lock, started_at, ended_at) "
                "VALUES (?, 'builder', ?, ?, ?, ?, ?, ?)",
                (tid, outcome or "running", outcome, summary, lock, started, None if outcome is None else started + 1),
            ).lastrowid
            if claimed:
                kb._append_event(conn, tid, "claimed", {"lock": lock, "run_id": run_id}, run_id=run_id)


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


def test_replay_historical_parks(conn):
    """Dec 20 audit: first park per card per UTC hour, since last reset. Only claimed
    non-infrastructure runs, in order; ciN/runN preserve target equality without PR data.
    Older parks include cases already fixed by ignoring synthesized rows.
    """
    actual, expected = [], []
    now = int(time.time())
    with Path(__file__).with_name('run_cap_replay.csv').open(newline='') as fixture:
        for case in csv.DictReader(fixture):
            tid = _card(conn)
            runs = []
            for window, age in [('older', 2 * DAY), ('last_day', 3600)]:
                for index, outcome in enumerate(case[window].split()):
                    summary = None
                    if outcome.startswith('ci'):
                        summary = f'WAKE_WHEN=ci:org/repo#1@{int(outcome[2:]):040x}'
                    elif outcome.startswith('run'):
                        summary = f'WAKE_WHEN=run:org/repo/{outcome[3:]}'
                    runs.append((tid, 'scheduled' if summary else outcome, summary, now - age + index))
            with kb.write_txn(conn):
                conn.executemany(
                    "INSERT INTO task_runs (task_id, profile, status, claim_lock, outcome, summary, started_at) "
                    "VALUES (?, 'builder', 'done', 'test', ?, ?, ?)", runs,
                )
            actual.append(kbrc.hit(conn, tid, now))
            expected.append(case['expected'] == 'pause')
    assert (actual.count(False), actual.count(True)) == (106, 7)
    assert actual == expected


@pytest.mark.parametrize('target', ['ci:org/repo#1@' + 'a' * 40, 'run:org/repo/123'])
def test_wake_that_only_renews_the_same_wait(conn, target):
    tid = _card(conn)
    _runs(conn, tid, 10)
    _runs(conn, tid, 1, ago=20, outcome='scheduled', summary=f'WAKE_WHEN={target} first wait')
    _runs(conn, tid, 1, ago=10, outcome='scheduled', summary=f'WAKE_WHEN={target} renewed after steer')
    assert _guard(conn, tid) is None
    _runs(conn, tid, 1, ago=5, outcome='scheduled', summary='WAKE_WHEN=run:org/repo/456')
    assert _guard(conn, tid) == 'run_cap'


def _renewals(conn, tid: str, n: int, target: str, *, first_ago: int = 1000) -> None:
    """``n`` consecutive scheduled wakes on one wait target, oldest first."""
    for i in range(n):
        _runs(conn, tid, 1, ago=first_ago - i, outcome='scheduled', summary=f'WAKE_WHEN={target} wake {i}')


def test_seventh_consecutive_renewal_counts_toward_the_daily_cap(conn):
    tid = _card(conn)
    _runs(conn, tid, 10, ago=5000)
    target = 'ci:org/repo#1@' + 'a' * 40
    # Ten crashes precede the first wait and six free renewals: 11 daily, 17 total.
    _renewals(conn, tid, 7, target, first_ago=1000)
    assert _guard(conn, tid) is None
    _renewals(conn, tid, 1, target, first_ago=993)
    assert _guard(conn, tid) == 'run_cap'


@pytest.mark.parametrize('handoff', [True, False], ids=['review_handoff', 'new_head'])
def test_progress_restarts_the_free_renewals(conn, handoff):
    tid = _card(conn)
    _runs(conn, tid, 9, ago=5000)
    target = 'ci:org/repo#1@' + 'a' * 40
    _renewals(conn, tid, 7, target, first_ago=2000)
    if handoff:
        _runs(conn, tid, 1, ago=1500, outcome='review_requested')
    else:
        target = 'ci:org/repo#1@' + 'b' * 40
    # Each chain charges its first wait and skips exactly six renewals.
    _renewals(conn, tid, 7, target, first_ago=1000)
    assert _guard(conn, tid) is None
    _renewals(conn, tid, 1, target, first_ago=993)
    assert _guard(conn, tid) == 'run_cap'


@pytest.mark.parametrize("outcome", ["rate_limited", "spawn_failed", "reclaimed"])
def test_infrastructure_outcomes_never_trip_either_cap(conn, outcome):
    tid = _card(conn)
    _runs(conn, tid, 50, outcome=outcome)
    _runs(conn, tid, 50, ago=3 * DAY, outcome=outcome)
    assert not kbrc.hit(conn, tid, int(time.time()))


@pytest.mark.parametrize("outcome", ["review_requested", "changes_requested", "completed"])
def test_progress_outcomes_skip_the_daily_cap_only(conn, outcome):
    tid = _card(conn)
    _runs(conn, tid, 38, outcome=outcome)
    assert not kbrc.hit(conn, tid, int(time.time()))
    # Completion still triggers the independent recent-success guard.
    _runs(conn, tid, 1, ago=1)  # 39 attempts in total
    assert _guard(conn, tid) == ("recent_success" if outcome == "completed" else None)
    # The 40 total counts them, so an endless handoff loop still pauses.
    _runs(conn, tid, 1, ago=2, outcome=outcome)
    assert kbrc.hit(conn, tid, int(time.time()))


def test_a_review_ping_pong_pauses_at_the_total(conn):
    tid = _card(conn)
    for i in range(40):
        outcome = ("review_requested", "changes_requested")[i % 2]
        _runs(conn, tid, 1, ago=(40 - i) * 7200, outcome=outcome)
    assert kbrc.hit(conn, tid, int(time.time()))


def test_a_spawn_failure_loop_never_trips_the_run_cap(conn):
    """Spawn failures keep their own limit elsewhere; they are not runs here."""
    tid = _card(conn)
    _runs(conn, tid, 100, outcome="spawn_failed", claimed=False)
    assert not kbrc.hit(conn, tid, int(time.time()))


def test_a_real_loop_of_crashed_runs_still_pauses(conn):
    tid = _card(conn)
    _runs(conn, tid, 12, outcome="crashed")
    assert kbrc.hit(conn, tid, int(time.time()))


@pytest.mark.parametrize("outcome", ["timed_out", "gave_up", "unknown", "scheduled"])
def test_claimed_attempts_count_by_default(conn, outcome):
    """A claimed run that timed out or gave up is a
    real run, so 12 of them in 24 h trip the daily cap (11 do not)."""
    tid = _card(conn)
    _runs(conn, tid, 11, outcome=outcome)
    assert not kbrc.hit(conn, tid, int(time.time()))
    _runs(conn, tid, 1, ago=1, outcome=outcome)
    assert kbrc.hit(conn, tid, int(time.time()))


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
    assert reason.startswith(kbrc.TAG)


def test_the_park_reason_names_the_configured_caps_in_plain_words(conn, monkeypatch, all_assignees_spawnable,
                                                                  spawns, spawn_fn):
    """The reason shows in Action Items and Captain triage: the configured caps, an owner tag the
    autopilot does not re-tag, the reset named in words, and no local path or raw SQL (#71 body)."""
    monkeypatch.setenv(PER_DAY_ENV, "5")
    monkeypatch.setenv(PER_CARD_ENV, "30")
    tid = _card(conn)
    _runs(conn, tid, 5)
    kbd.dispatch_once(conn, spawn_fn=spawn_fn)
    reason = [e.payload["reason"] for e in kb.list_events(conn, tid) if e.kind == "blocked"][-1]
    assert reason.startswith("[captain:run-cap] ")
    assert "5 runs in 24 h or 30 runs in total" in reason
    assert "skipped handoffs, verdicts, completions" in reason
    assert f"{kbrc.FREE_RENEWALS} renewals in a row" in reason
    assert "total counted every run" in reason
    assert "run_cap_reset" in reason
    for raw in ("sqlite3", "kanban.db", "~/", "insert", "12 in 24 h", "40"):
        assert raw not in reason
    # A cap turned off is not named.
    monkeypatch.setenv(PER_DAY_ENV, "0")
    assert "(30 runs in total)" in kbrc.park_reason()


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

CAP_PARK = "[captain:run-cap] Too many runs without finishing"
LEGACY_CAP_PARK = "[run-cap] Too many runs without finishing"  # #71's reason, still on old parks


def test_a_reset_lifts_the_daily_cap(conn):
    tid = _card(conn)
    _runs(conn, tid, 12, ago=3600)
    assert _guard(conn, tid) == "run_cap"
    _reset(conn, tid, ago=60)
    assert _guard(conn, tid) is None
    # Runs after the reset count toward the daily cap again.
    _runs(conn, tid, 12, ago=1)
    assert _guard(conn, tid) == "run_cap"


@pytest.mark.parametrize("summary", [CAP_PARK, LEGACY_CAP_PARK, f"[captain:untagged] {LEGACY_CAP_PARK}"])
def test_the_caps_own_park_runs_do_not_count(conn, summary):
    tid = _card(conn)
    _runs(conn, tid, 50, outcome="blocked", summary=summary, claimed=False)
    assert not kbrc.hit(conn, tid, int(time.time()))


def test_claimed_blocked_runs_still_count(conn):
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
    """The autopilot's untagged pass re-parked #71's owner-less ``[run-cap]`` park as
    ``[captain:untagged] <reason>`` (unblock + block), booking a second zero-length blocked run; the
    owner tag now keeps it from doing so, but whatever re-park lands, neither row may count, or a
    card one real run under the cap stays capped forever."""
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
    assert any(s.startswith(CAP_PARK) for s in summaries)
    assert any(s.startswith(f"[captain:untagged] {CAP_PARK}") for s in summaries)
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
    """The actual handoff in _review_card must not spend the twelfth attempt."""
    _runs(conn, tid, 11)
    assert not kbrc.hit(conn, tid, int(time.time()))
    _runs(conn, tid, 1)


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
    assert reason.startswith(kbrc.TAG)


def test_a_parked_review_card_unblocks_back_to_review(conn, all_assignees_spawnable, spawns, spawn_fn):
    """The park keeps the review lane as the source phase, so an unblock resumes the review."""
    tid = _review_card(conn)
    _at_the_daily_cap(conn, tid)
    kbd.dispatch_once(conn, spawn_fn=spawn_fn)
    assert kb.get_task(conn, tid).status == "blocked"
    assert kb.unblock_task(conn, tid)
    assert kb.get_task(conn, tid).status == "review"


# ---- only claimed runs count (t_122e17bd, Nov 30) ------------------------------------------------
# On the live board t_861824ef counted 54 rows with 1 claimed run and t_635f02cb 37 with 0: every
# transition on an unclaimed card books a synthesized row (``_synthesize_ended_run``), and those
# counted as runs. Each kind below is driven through its real API with the daily cap at 1, so one
# counted row would cap the card.


def _readied(conn) -> str:
    tid = _card(conn)
    assert kb.get_task(conn, tid).status == "ready"
    return tid


def _action_items_park(conn, tid):
    assert kb.block_task(conn, tid, kind="needs_input", actor="action-items",
                         reason="[awaiting-approval:merge] merge owner/repo#12 at abc1234")


def _executor_completion(conn, tid):
    assert kb.complete_task(conn, tid, summary="[action-done:merge] merged owner/repo#12")


def _scheduled_park(conn, tid):
    assert kb.schedule_task(conn, tid, reason="[wip-limit] the builder lane is full")


def _review_handoff(conn, tid):
    assert kb.request_review(conn, tid, summary="ready for review", reviewer="reviewer")


def _needs_attention_block(conn, tid):
    assert kb.block_task(conn, tid, kind="needs_input", actor="autopilot",
                         reason="[needs-attention] turn budget spent twice")


def _retag_of_a_non_cap_park(conn, tid):
    assert kb.block_task(conn, tid, kind="needs_input", reason="which account?")
    assert kb.unblock_task(conn, tid)
    assert kb.block_task(conn, tid, kind="needs_input", actor="autopilot",
                         reason="[captain:untagged] which account?")


@pytest.mark.parametrize("transition", [
    _action_items_park, _executor_completion, _scheduled_park, _review_handoff, _needs_attention_block,
    _retag_of_a_non_cap_park,
], ids=lambda f: f.__name__.lstrip("_"))
def test_synthesized_rows_are_not_runs(conn, monkeypatch, transition):
    monkeypatch.setenv(PER_DAY_ENV, "1")
    monkeypatch.setenv(PER_CARD_ENV, "1")
    tid = _readied(conn)
    transition(conn, tid)
    rows = conn.execute("SELECT claim_lock FROM task_runs WHERE task_id = ?", (tid,)).fetchall()
    assert rows and all(r[0] is None for r in rows)  # the transition really booked a synthesized row
    assert not kbrc.hit(conn, tid, int(time.time()))


def test_eleven_claimed_runs_under_many_synthesized_rows_still_spawn(conn, all_assignees_spawnable, spawns,
                                                                     spawn_fn):
    """t_68713ef1 and t_922ebb42: 11 claimed runs plus a synthesized row hit 12 counted rows in 24 h."""
    tid = _card(conn)
    _runs(conn, tid, 11)
    for outcome, summary in (("blocked", "[awaiting-approval:merge] x"), ("scheduled", "[wip-limit] lane full"),
                             ("review_requested", "ready"), ("completed", "[action-done:merge] y"),
                             ("blocked", "[needs-attention] z")):
        # Two hours back: past ``recent_success``'s window, inside the daily cap's.
        _runs(conn, tid, 10, ago=7200, outcome=outcome, summary=summary, claimed=False)
    assert not kbrc.hit(conn, tid, int(time.time()))
    kbd.dispatch_once(conn, spawn_fn=spawn_fn)
    assert spawns == [tid]


def test_a_claim_event_alone_counts_a_run(conn):
    """The import case's key: a lock-less row with its ``claimed`` event is a real run."""
    tid = _card(conn)
    _runs(conn, tid, 12, claimed=False)
    assert not kbrc.hit(conn, tid, int(time.time()))
    with kb.write_txn(conn):
        for (run_id,) in conn.execute("SELECT id FROM task_runs WHERE task_id = ?", (tid,)).fetchall():
            kb._append_event(conn, tid, "claimed", {"run_id": run_id}, run_id=run_id)
    assert kbrc.hit(conn, tid, int(time.time()))


def test_a_claim_lock_alone_counts_a_run_after_gc_events(conn):
    """``gc_events`` prunes a done card's events after 30 days while its runs keep their lock: the
    lock must still count them when the card is reopened."""
    tid = _card(conn)
    _runs(conn, tid, 12, ago=3600)
    with kb.write_txn(conn):
        conn.execute("DELETE FROM task_events WHERE task_id = ?", (tid,))
    assert kbrc.hit(conn, tid, int(time.time()))


# ---- the park binds to the lane the guard judged (#71 body, pre-existing window) -----------------


def test_a_card_claimed_between_guard_and_park_keeps_its_run(conn):
    """A manual ``hermes kanban claim`` between the guard and the park: ``block_task``'s CAS used
    to accept ``running`` too, so the park ended the fresh claim's run."""
    tid = _card(conn)
    _runs(conn, tid, 12)
    assert _guard(conn, tid) == "run_cap"
    claimed = kb.claim_task(conn, tid)
    assert claimed is not None
    kbrc.record_guarded(conn, tid, "run_cap", lane="ready")
    task = kb.get_task(conn, tid)
    assert (task.status, task.current_run_id) == ("running", claimed.current_run_id)
    assert not [e for e in kb.list_events(conn, tid) if e.kind == "blocked"]
    run = conn.execute("SELECT ended_at FROM task_runs WHERE id = ?", (claimed.current_run_id,)).fetchone()
    assert run[0] is None


def test_from_lane_must_be_a_lane_the_caller_may_move(conn):
    tid = _card(conn)
    with pytest.raises(ValueError):
        kb.block_task(conn, tid, kind="needs_input", reason="x", from_lane="review")
    with pytest.raises(ValueError):
        kb.block_task(conn, tid, kind="needs_input", reason="x", from_lane="todo", allow_review=True)
    assert kb.get_task(conn, tid).status == "ready"
