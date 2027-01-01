"""Provider health breaker: a quota wall (exit 75) or lost login (exit 78) pauses every profile on
the same ``model.provider`` instead of respawning each card into the dead provider.

Regression for the Nov 13 incident: 36 runs across 5 profiles on one Claude subscription exited 75
and every card kept respawning; seven exit-78 runs were each parked although the cause was
provider-wide.
"""

from __future__ import annotations

import argparse
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_health as kbh
from hermes_cli import kanban_db_provider_breaker as kbpb
from datetime import UTC

CLAUDE = "claude-sub"


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(kb, "_pid_alive", lambda _pid: False)
    monkeypatch.setattr(kbd, "_recent_worker_exits", {})
    monkeypatch.setattr(kbd, "_system_memory_sample", dict)
    kbpb._provider_cache.clear()
    for name, provider in (("p1", CLAUDE), ("p2", CLAUDE), ("p3", "openai")):
        prof = home / "profiles" / name
        prof.mkdir(parents=True)
        (prof / "config.yaml").write_text(f"model:\n  provider: {provider}\n")
    kb.init_db()
    with kbc.connect_closing() as conn:
        yield conn, home


class _Spawner:
    def __init__(self):
        self.pid = 81000

    def __call__(self, task, workspace):
        self.pid += 1
        return self.pid


def _run_and_exit(conn, tid, code, *, host_pid):
    """Claim ``tid`` on this host with a dead worker pid that exited ``code``."""
    host = kb._claimer_id().split(":", 1)[0]
    assert kb.claim_task(conn, tid, claimer=f"{host}:w{host_pid}") is not None
    conn.execute("UPDATE tasks SET worker_pid = ?, worker_started_at = NULL WHERE id = ?", (host_pid, tid))
    conn.commit()
    kbd._record_worker_exit(host_pid, code << 8)


def _breaker(conn, provider=CLAUDE):
    return kbpb._load(conn, provider)


def test_provider_resolves_from_profile_config_else_profile_name(board):
    assert kbpb.provider_for_profile("p1") == kbpb.provider_for_profile("p2") == CLAUDE
    assert kbpb.provider_for_profile("p3") == "openai"
    assert kbpb.provider_for_profile("no-such-profile") == "no-such-profile"


def test_three_quota_exits_trip_breaker_pause_provider_and_spare_other_provider(board):
    conn, _ = board
    cards = [kb.create_task(conn, title=f"c{i}", assignee="p1" if i % 2 else "p2") for i in range(3)]
    for i, tid in enumerate(cards):
        _run_and_exit(conn, tid, kb.KANBAN_RATE_LIMIT_EXIT_CODE, host_pid=82000 + i)
    fourth = kb.create_task(conn, title="c4", assignee="p2")
    other = kb.create_task(conn, title="o1", assignee="p3")

    res = kbd.dispatch_once(conn, spawn_fn=_Spawner())

    rec = _breaker(conn)
    assert rec["state"] == "open" and rec["reason"] == "quota" and rec["trip_id"]
    assert set(rec["profiles"]) == {"p1", "p2"}
    paused = {tid for tid, reason in res.respawn_guarded if reason == "provider_paused"}
    assert fourth in paused and set(cards) <= paused
    assert [s[0] for s in res.spawned] == [other]
    assert "provider_paused=" in kbh.describe_suppression([res])
    # Requeued, never counted as failures.
    assert all(kb.get_task(conn, t).consecutive_failures == 0 for t in cards)


def test_two_quota_exits_do_not_trip(board):
    conn, _ = board
    for i in range(2):
        kbpb.record_exit(conn, "p1", "rate_limited", text="429")
    assert _breaker(conn)["state"] == "closed"
    assert not kbpb.paused(conn, "p1")


def test_half_open_allows_exactly_one_probe_per_interval_and_success_closes(board):
    conn, _ = board
    t0 = int(time.time()) - 200
    for _ in range(3):
        kbpb.record_exit(conn, "p1", "rate_limited", text="429 too many requests", now=t0)
    trip = _breaker(conn)["trip_id"]
    assert kbpb.paused(conn, "p2", now=t0 + 10)
    kbpb.refresh(conn, now=t0 + 10)
    assert _breaker(conn)["state"] == "open"

    kbpb.refresh(conn, now=t0 + 90)
    assert _breaker(conn)["state"] == "half_open"
    probe = kb.create_task(conn, title="probe", assignee="p1")
    assert kbpb.take_probe(conn, "p1", probe, now=t0 + 90)
    assert not kbpb.take_probe(conn, "p2", "t_other", now=t0 + 91)  # one probe per interval
    assert kbpb.paused(conn, "p2", now=t0 + 91)

    claimed = kb.claim_task(conn, probe)
    assert kb.complete_task(conn, probe, summary="ok", expected_run_id=claimed.current_run_id)
    kbpb.refresh(conn)
    rec = _breaker(conn)
    assert rec["state"] == "closed" and rec["trip_id"] == trip
    assert not kbpb.paused(conn, "p1")


def test_probe_quota_exit_reopens_with_same_trip_id(board):
    conn, _ = board
    t0 = int(time.time()) - 200
    for _ in range(3):
        kbpb.record_exit(conn, "p1", "rate_limited", now=t0)
    trip = _breaker(conn)["trip_id"]
    kbpb.refresh(conn, now=t0 + 90)
    assert kbpb.take_probe(conn, "p1", "t_probe", now=t0 + 90)
    assert kbpb.record_exit(conn, "p1", "rate_limited", text="429 again", now=t0 + 95) == "open"
    rec = _breaker(conn)
    assert rec["trip_id"] == trip and rec["probe_task_id"] is None
    assert rec["next_probe_at"] == t0 + 95 + kbpb.DEFAULT_PROBE_SECONDS


def test_known_reset_holds_probes_until_credentials_change(board):
    conn, home = board
    now = int(time.time())
    for _ in range(3):
        kbpb.record_exit(conn, "p1", "rate_limited", text="You've hit your weekly limit, resets in 2 days. "
                         f"reset_at={now + 2 * 86400}", now=now)
    rec = _breaker(conn)
    # A far reset still gets a slow probe: never more than max_probe_wait_seconds away.
    assert rec["reset_at"] == now + 2 * 86400 and rec["next_probe_at"] == now + kbpb.DEFAULT_MAX_PROBE_WAIT_SECONDS
    kbpb.refresh(conn, now=now + 600)
    assert _breaker(conn)["state"] == "open"  # probe time passed, reset_at did not

    (home / "profiles" / "p1" / "auth.json").write_text("{}")  # an account was added
    kbpb.refresh(conn, now=now + 601)
    rec = _breaker(conn)
    assert rec["state"] == "half_open" and rec["next_probe_at"] == now + 601
    assert kbpb.take_probe(conn, "p1", "t_probe", now=now + 601)


def test_exit_78_while_auth_breaker_open_requeues_instead_of_parking(board):
    conn, _ = board
    for _ in range(3):
        kbpb.record_exit(conn, "p2", "terminal_provider", text="no usable login")
    assert _breaker(conn)["reason"] == "auth"
    tid = kb.create_task(conn, title="t", assignee="p1")
    _run_and_exit(conn, tid, kb.KANBAN_TERMINAL_PROVIDER_EXIT_CODE, host_pid=83001)

    crashed = kbd.detect_crashed_workers(conn)

    assert tid not in crashed
    assert tid in kbd.detect_crashed_workers._last_rate_limited
    task = kb.get_task(conn, tid)
    assert task.status == "ready" and task.consecutive_failures == 0


def test_three_simultaneous_login_failures_park_no_card(board):
    conn, _ = board
    cards = [kb.create_task(conn, title=f"c{i}", assignee="p1") for i in range(3)]
    for i, tid in enumerate(cards):
        _run_and_exit(conn, tid, kb.KANBAN_TERMINAL_PROVIDER_EXIT_CODE, host_pid=84000 + i)

    kbd.detect_crashed_workers(conn)

    assert _breaker(conn)["state"] == "open"
    assert [kb.get_task(conn, t).status for t in cards] == ["ready"] * 3


def test_lone_exit_78_still_parks(board):
    conn, _ = board
    tid = kb.create_task(conn, title="t", assignee="p1")
    _run_and_exit(conn, tid, kb.KANBAN_TERMINAL_PROVIDER_EXIT_CODE, host_pid=85001)

    assert tid in kbd.detect_crashed_workers(conn)

    assert kb.get_task(conn, tid).status == "blocked"
    assert _breaker(conn)["state"] == "closed"


def test_breaker_survives_reconnect(board):
    conn, _ = board
    for _ in range(3):
        kbpb.record_exit(conn, "p1", "rate_limited")
    with kbc.connect_closing() as fresh:
        assert kbpb.paused(fresh, "p2")


@pytest.mark.parametrize("text,expected_delta", [
    ("Retry-After: 120", 120),
    ('{"error": {"retry_after": 3600}}', 3600),
    ("nothing here", None),
])
def test_parse_reset_at(text, expected_delta):
    now = 1_794_600_000
    got = kbpb.parse_reset_at(text, now=now)
    assert (got - now if got is not None else None) == expected_delta


def test_parse_reset_at_month_day_is_in_the_future():
    now = int(time.mktime((2026, 11, 13, 10, 0, 0, 0, 0, -1)))
    got = kbpb.parse_reset_at("429 weekly limit, resets Nov 17", now=now)
    assert time.localtime(got)[:3] == (2026, 11, 17)


def test_message_is_redacted_and_bounded():
    msg = kbpb.redact_message("bad key sk-ant-api03-" + "A" * 80 + " " + "x" * 400)
    assert len(msg) <= kbpb.MESSAGE_MAX_CHARS and "A" * 40 not in msg


@pytest.mark.parametrize("secret", [
    "sk-ant-api03-" + "Zq7xR2mK9pL4vN8wT1yB6cD3fG5hJ0sA" * 2,
    "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyLTQyIn0.dBjftJeZ4CVPmB92K27uhbUJU1p1r_wW1gFWFOEjXk",
])
def test_real_token_shapes_never_reach_the_stored_message(board, secret):
    conn, _ = board
    for _ in range(3):
        kbpb.record_exit(conn, "p1", "rate_limited", text=f"429 weekly limit for {secret} resets Nov 17")
    stored = _breaker(conn)["message"]
    assert "weekly limit" in stored
    assert secret not in stored and secret.split()[-1][:24] not in stored


def test_far_reset_still_probes_after_max_wait(board):
    conn, _ = board
    now = int(time.time())
    for _ in range(3):
        kbpb.record_exit(conn, "p1", "rate_limited", text=f"weekly limit reset_at={now + 4 * 86400}", now=now)
    kbpb.refresh(conn, now=now + kbpb.DEFAULT_MAX_PROBE_WAIT_SECONDS - 1)
    assert _breaker(conn)["state"] == "open"
    kbpb.refresh(conn, now=now + kbpb.DEFAULT_MAX_PROBE_WAIT_SECONDS)
    assert _breaker(conn)["state"] == "half_open"
    assert kbpb.take_probe(conn, "p2", "t_probe", now=now + kbpb.DEFAULT_MAX_PROBE_WAIT_SECONDS)


def test_claude_code_login_change_half_opens(board, tmp_path):
    """A Claude-subscription profile has no auth.json: its login is Claude Code's shared OAuth file.
    Swapping the account there (Nov 13 16:48) must half-open the breaker before reset_at."""
    conn, _ = board
    now = int(time.time())
    for _ in range(3):
        kbpb.record_exit(conn, "p1", "rate_limited", text=f"reset_at={now + 2 * 86400}", now=now)
    kbpb.refresh(conn, now=now + 60)
    assert _breaker(conn)["state"] == "open"
    login = tmp_path / ".claude" / ".credentials.json"
    login.parent.mkdir()
    login.write_text("{}")
    kbpb.refresh(conn, now=now + 61)
    assert _breaker(conn)["state"] == "half_open"


def test_operator_probe_and_reset_through_cli(board, capsys):
    from hermes_cli import kanban as kcli
    conn, _ = board
    now = int(time.time())
    for _ in range(3):
        kbpb.record_exit(conn, "p1", "rate_limited", text=f"reset_at={now + 2 * 86400}", now=now)
    trip = _breaker(conn)["trip_id"]

    assert kcli._cmd_health(argparse.Namespace(json=True, probe=CLAUDE, reset=None)) == 0
    rec = _breaker(conn)
    assert rec["state"] == "half_open" and rec["trip_id"] == trip
    assert kbpb.take_probe(conn, "p2", "t_probe")

    assert kcli._cmd_health(argparse.Namespace(json=True, probe=None, reset=CLAUDE)) == 0
    assert _breaker(conn)["state"] == "closed" and not kbpb.paused(conn, "p1")
    assert kcli._cmd_health(argparse.Namespace(json=True, probe=None, reset=CLAUDE)) == 1  # nothing open
    assert "no open breaker" in capsys.readouterr().err


def test_config_yaml_drives_breaker(board):
    conn, home = board
    (home / "config.yaml").write_text(
        "kanban:\n  provider_breaker:\n    failures: 2\n    window_seconds: 60\n"
        "    probe_seconds: 30\n    max_probe_wait_seconds: 120\n")
    assert kbpb.settings() == kbpb.BreakerSettings(failures=2, window_seconds=60, probe_seconds=30,
                                                   max_probe_wait_seconds=120)
    t0 = int(time.time()) - 500
    kbpb.record_exit(conn, "p1", "rate_limited", now=t0)
    kbpb.record_exit(conn, "p1", "rate_limited", now=t0 + 61)  # outside the 60 s window
    assert _breaker(conn)["state"] == "closed"
    kbpb.record_exit(conn, "p1", "rate_limited", text=f"reset_at={t0 + 86400}", now=t0 + 62)
    rec = _breaker(conn)
    assert rec["state"] == "open" and rec["next_probe_at"] == t0 + 62 + 120


def test_auth_trip_releases_a_card_a_lone_78_parked_in_the_window(board):
    conn, _ = board
    first = kb.create_task(conn, title="first", assignee="p1")
    _run_and_exit(conn, first, kb.KANBAN_TERMINAL_PROVIDER_EXIT_CODE, host_pid=86001)
    kbd.detect_crashed_workers(conn)
    assert kb.get_task(conn, first).status == "blocked"  # alone, it parked

    for _ in range(2):
        kbpb.record_exit(conn, "p2", "terminal_provider", text="no usable login")

    assert _breaker(conn)["reason"] == "auth"
    task = kb.get_task(conn, first)
    assert task.status == "ready" and task.consecutive_failures == 0
    unblocked = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = 'unblocked'",
                             (first,)).fetchall()
    assert unblocked and '"provider_breaker"' in unblocked[-1]["payload"]


def _trip(conn, now):
    for _ in range(3):
        kbpb.record_exit(conn, "p1", "rate_limited", text="429", now=now)


def test_operator_reset_between_scan_and_write_survives_refresh(board, monkeypatch):
    """An operator --reset from another process after refresh() scanned the rows wins."""
    conn, _ = board
    t0 = int(time.time()) - 200
    _trip(conn, t0)
    scan = kbpb.all_breakers

    def scan_then_operator_reset(c):
        rows = scan(c)
        with kbc.connect_closing() as other:
            assert kbpb.reset_breaker(other, CLAUDE)
        return rows  # stale: still open

    monkeypatch.setattr(kbpb, "all_breakers", scan_then_operator_reset)
    kbpb.refresh(conn, now=t0 + 90)  # the stale row alone would go half_open
    assert _breaker(conn)["state"] == "closed"


@pytest.mark.parametrize("operator, expected", [("reset", "closed"), ("probe", "half_open")])
def test_operator_action_between_read_and_note_survives_paused(board, monkeypatch, operator, expected):
    """paused(note=True) adding a held-back profile must not save the stale row over an
    operator --reset/--probe that landed after its first read."""
    conn, _ = board
    now = int(time.time())
    _trip(conn, now)
    active, raced = kbpb._active, []

    def read_then_operator(c, profile):
        rec = active(c, profile)
        if not raced:
            raced.append(True)
            with kbc.connect_closing() as other:
                act = kbpb.reset_breaker if operator == "reset" else kbpb.probe_now
                assert act(other, CLAUDE, now=now)
        return rec

    monkeypatch.setattr(kbpb, "_active", read_then_operator)
    assert not kbpb.paused(conn, "p2", now=now, note=True)  # the fresh row no longer holds
    rec = _breaker(conn)
    assert rec["state"] == expected and "p2" not in rec["profiles"]


# ---------------------------------------------------------------- the breaker follows the card's provider

CODEX = "openai-codex"
_CLEAR_OVERRIDE_TRIGGER = """
CREATE TRIGGER pool_clears_override AFTER UPDATE OF status ON tasks
WHEN OLD.status = 'running' AND NEW.status = 'ready'
BEGIN UPDATE tasks SET model_override = NULL, provider_override = NULL WHERE id = NEW.id; END;
"""


def _codex_card(conn, title, assignee="p1"):
    """A card of a Claude profile leased to Codex, as the builder pool does it."""
    tid = kb.create_task(conn, title=title, assignee=assignee)
    conn.execute("UPDATE tasks SET model_override = 'm', provider_override = ? WHERE id = ?", (CODEX, tid))
    conn.commit()
    return tid


def _exit_payload(conn, tid):
    row = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = 'rate_limited' "
                       "ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
    return kb._json_dict(row["payload"])


def test_quota_exits_of_codex_cards_open_the_codex_breaker_only(board):
    conn, _ = board
    cards = [_codex_card(conn, f"c{i}") for i in range(3)]
    for i, tid in enumerate(cards):
        _run_and_exit(conn, tid, kb.KANBAN_RATE_LIMIT_EXIT_CODE, host_pid=87000 + i)
    kbd.detect_crashed_workers(conn)

    assert _breaker(conn, CODEX)["state"] == "open"
    assert _breaker(conn, CLAUDE) is None
    assert {_exit_payload(conn, t)["provider"] for t in cards} == {CODEX}  # the run says who refused it
    claude_card = kb.create_task(conn, title="claude", assignee="p1")
    other_codex = _codex_card(conn, "other codex")
    assert not kbpb.paused(conn, "p1", task_id=claude_card)
    assert kbpb.paused(conn, "p1", task_id=other_codex)
    assert kbpb.take_probe(conn, "p1", claude_card)
    assert not kbpb.take_probe(conn, "p1", other_codex)


def test_dispatch_once_pauses_codex_not_claude_when_the_pool_clears_the_override(board):
    conn, _ = board
    conn.executescript(_CLEAR_OVERRIDE_TRIGGER)
    cards = [_codex_card(conn, f"c{i}") for i in range(3)]
    for i, tid in enumerate(cards):
        _run_and_exit(conn, tid, kb.KANBAN_RATE_LIMIT_EXIT_CODE, host_pid=88000 + i)
    claude_card = kb.create_task(conn, title="claude", assignee="p1")
    other_codex = _codex_card(conn, "other codex")

    res = kbd.dispatch_once(conn, spawn_fn=_Spawner())

    assert kb.get_task(conn, cards[0]).provider_override is None  # the trigger did clear it
    assert _breaker(conn, CODEX)["state"] == "open" and _breaker(conn, CLAUDE) is None
    assert (other_codex, "provider_paused") in res.respawn_guarded
    assert claude_card in [s[0] for s in res.spawned]


def test_login_failures_of_codex_cards_act_on_codex_cards_only(board):
    conn, _ = board
    conn.executescript(_CLEAR_OVERRIDE_TRIGGER)
    lone_codex, lone_claude = _codex_card(conn, "lone codex"), kb.create_task(conn, title="lone claude", assignee="p1")
    for i, tid in enumerate((lone_codex, lone_claude)):
        _run_and_exit(conn, tid, kb.KANBAN_TERMINAL_PROVIDER_EXIT_CODE, host_pid=89000 + i)
        kbd.detect_crashed_workers(conn)
    assert {kb.get_task(conn, t).status for t in (lone_codex, lone_claude)} == {"blocked"}  # lone 78s park

    # release_auth_parks: the Codex trip frees the Codex card, not the Claude one.
    for _ in range(2):
        kbpb.record_exit(conn, "p1", "terminal_provider", text="no usable login", provider=CODEX)
    assert _breaker(conn, CODEX)["reason"] == "auth"
    assert kb.get_task(conn, lone_codex).status == "ready"
    assert kb.get_task(conn, lone_claude).status == "blocked"
    assert _breaker(conn, CLAUDE)["state"] == "closed"


def test_rebook_tripped_spares_earlier_codex_exits_in_the_same_sweep(board):
    conn, _ = board
    conn.executescript(_CLEAR_OVERRIDE_TRIGGER)
    cards = [_codex_card(conn, f"c{i}") for i in range(3)]
    claude = kb.create_task(conn, title="claude", assignee="p1")
    for i, tid in enumerate([*cards, claude]):
        _run_and_exit(conn, tid, kb.KANBAN_TERMINAL_PROVIDER_EXIT_CODE, host_pid=89100 + i)
    assert _breaker(conn, CODEX) is None

    # Only the tripping exit can requeue immediately. Earlier exits have already lost their overrides.
    assert kbd.detect_crashed_workers(conn) == [claude]
    breaker = _breaker(conn, CODEX)
    assert breaker and breaker["reason"] == "auth" and breaker["state"] == "open"
    blocked = kb.get_task(conn, claude)
    assert blocked and blocked.status == "blocked"
    for tid in cards:
        card = kb.get_task(conn, tid)
        assert card and card.provider_override is None
        assert card.status == "ready" and card.consecutive_failures == 0


def test_old_login_failures_without_provider_use_the_profile_for_release_and_rebooking(board):
    conn, _ = board
    parked = kb.create_task(conn, title="parked", assignee="p1")
    _run_and_exit(conn, parked, kb.KANBAN_TERMINAL_PROVIDER_EXIT_CODE, host_pid=89200)
    kbd.detect_crashed_workers(conn)
    before = kb.get_task(conn, parked)
    assert before and before.status == "blocked"
    conn.execute("UPDATE task_events SET payload = json_remove(payload, '$.provider') "
                 "WHERE task_id = ? AND kind = 'crashed'", (parked,))
    conn.commit()

    # Recreate the same old payload shape for a crash still awaiting accounting.
    pending = kb.create_task(conn, title="pending", assignee="p1")
    _run_and_exit(conn, pending, kb.KANBAN_TERMINAL_PROVIDER_EXIT_CODE, host_pid=89201)
    sweep = kbd._reclaim_dead_workers(conn, board=None)
    assert sweep.crashed == [pending]
    sweep.crash_details[0][3].event_payload.pop("provider")
    kbpb.record_exit(conn, "p1", "terminal_provider", text="no usable login")
    after = kb.get_task(conn, parked)
    assert after and after.status == "ready" and after.consecutive_failures == 0
    assert kbpb.rebook_tripped(conn, sweep).rate_limited == [pending]


def test_card_without_override_is_booked_against_its_profile_provider(board):
    conn, _ = board
    cards = [kb.create_task(conn, title=f"c{i}", assignee="p1") for i in range(3)]
    for i, tid in enumerate(cards):
        _run_and_exit(conn, tid, kb.KANBAN_RATE_LIMIT_EXIT_CODE, host_pid=90000 + i)
    kbd.detect_crashed_workers(conn)

    assert _breaker(conn)["state"] == "open" and _breaker(conn, CODEX) is None
    assert _exit_payload(conn, cards[0])["provider"] == CLAUDE
    assert kbpb.paused(conn, "p2") and kbpb.paused(conn, "p2", task_id=kb.create_task(conn, title="n", assignee="p2"))


def _epoch(*args, zone):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return int(datetime(*args, tzinfo=ZoneInfo(zone)).timestamp())


CLOCK_TEXT = "You've hit your 5-hour limit · resets 1:10pm (America/Chicago)"


def test_parse_reset_at_clock_time_is_the_next_one_in_the_named_zone():
    assert kbpb.parse_reset_at(CLOCK_TEXT, _epoch(2026, 12, 18, 12, 0, zone="America/Chicago")) \
        == _epoch(2026, 12, 18, 13, 10, zone="America/Chicago")
    # Already past today: tomorrow's.
    assert kbpb.parse_reset_at(CLOCK_TEXT, _epoch(2026, 12, 18, 14, 0, zone="America/Chicago")) \
        == _epoch(2026, 12, 19, 13, 10, zone="America/Chicago")


def test_parse_reset_at_clock_time_with_unknown_zone_uses_the_fallback_zone():
    from datetime import timezone
    now = _epoch(2026, 12, 18, 9, 0, zone="UTC")
    text = "You've hit your 5-hour limit · resets 1:10pm (Mars/Olympus)"
    assert kbpb.parse_reset_at(text, now, tz=UTC) == _epoch(2026, 12, 18, 13, 10, zone="UTC")
    assert time.localtime(kbpb.parse_reset_at(text, now))[3:5] == (13, 10)  # no tz: the host's zone


@pytest.mark.parametrize("text,seconds", [
    ("The ChatGPT or Codex Subscription is rate-limiting requests: its usage limit resets in ~106h", 106 * 3600),
    ("Limit resets at 15:59 (in 105h 36m).", 105 * 3600 + 36 * 60),
    ("weekly limit, resets in 4hr 5min", 4 * 3600 + 5 * 60),
])
def test_parse_reset_at_duration(text, seconds):
    now = 1_794_600_000
    assert kbpb.parse_reset_at(text, now) == now + seconds


def test_parse_reset_at_dated_text_and_earlier_formats_keep_their_order():
    now = int(time.mktime((2026, 11, 13, 10, 0, 0, 0, 0, -1)))
    assert time.localtime(kbpb.parse_reset_at("weekly limit, resets Nov 17, 5pm", now))[:4] == (2026, 11, 17, 17)
    # An explicit epoch / Retry-After still wins over a duration in the same text.
    assert kbpb.parse_reset_at("resets in ~2h reset_at=1794700000", now) == 1794700000
    assert kbpb.parse_reset_at("Retry-After: 120, resets in ~2h", now) == now + 120
    assert kbpb.parse_reset_at("resets in a while", now) is None
    assert kbpb.parse_reset_at("tests ran (in 5m 2s) then the login failed", now) is None
