"""Hold lines on the blocking page: who paused a card, what ends it, and when it may be over."""

import json
import re
import sqlite3
import subprocess
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli import kanban_db as kb
from plugins.kanban.dashboard import holds, plugin_api

PARKED = 1_000_000  # when every card here was parked; comments are older or newer than this
PAST = "SCHEDULED_UNTIL=2020-12-28T09:00:00Z"
FUTURE = "SCHEDULED_UNTIL=2099-01-10T00:00:00Z"


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "board.db"
    kb.init_db(path)
    monkeypatch.setattr(kb, "kanban_db_path", lambda board: path)
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        yield conn
    conn.close()


@pytest.fixture(autouse=True)
def fresh_cache():
    holds._cache.clear()
    yield
    holds._cache.clear()


def add(db, key, status, title=None):
    db.execute(
        "INSERT INTO tasks (id,title,status,created_at,workspace_kind) VALUES (?,?,?,?,?)",
        (key, title or "Build " + key, status, PARKED, "scratch"),
    )


def park(db, key, reason, status="scheduled", title=None):
    add(db, key, status, title)
    db.execute(
        "INSERT INTO task_events(task_id,kind,payload,created_at) VALUES (?,?,?,?)",
        (key, status, json.dumps({"reason": reason}), PARKED),
    )


def comment(db, key, body, at=PARKED + 100):
    db.execute(
        "INSERT INTO task_comments(task_id,author,body,created_at) VALUES (?,?,?,?)",
        (key, "captain", body, at),
    )


def hold_of(db, key="hold"):
    from plugins.kanban.dashboard.blockers import read_blockers

    return read_blockers(db, "default")["cards"][key].get("hold")


@pytest.mark.parametrize(
    "tag,who",
    [
        ("jack", "Paused by Jack"),
        ("captain", "Paused by Captain"),
        ("main-captain", "Paused by Captain"),
        ("engineering", "Paused by Engineering"),
        ("apple-support", "On hold, waiting for Apple Support"),
        ("anurag", "On hold, waiting for Anurag"),
        ("release", "On hold, waiting for Release"),
    ],
)
def test_who_paused_it(db, tag, who):
    park(db, "hold", f"[hold:{tag}] anything")
    assert hold_of(db)["who"] == who


def test_holds_apply_wherever_the_card_is_grouped_and_to_untagged_freezes(db):
    # Tagged but grouped as a merge wait, and a freeze with no tag at all (in the Holds group).
    park(db, "hold", "[hold:jack] mobile freeze until #4379 merges WAKE_WHEN=merged:cybership-io/v2#4379")
    park(db, "freeze", "mobile freeze, back after the next release")
    park(db, "plain", "[needs-jack:decision]", status="blocked")
    from plugins.kanban.dashboard.blockers import read_blockers

    cards = read_blockers(db, "default")["cards"]
    assert cards["hold"]["group"] == "Waiting on a merge or release"
    assert cards["hold"]["hold"]["who"] == "Paused by Jack"
    assert cards["freeze"]["group"] == "Holds" and cards["freeze"]["hold"]["who"] == "On hold"
    assert "hold" not in cards["plain"]
    # The card's own reason line is unchanged, so an old page still reads it.
    assert cards["hold"]["reason"] == "Waiting for #4379"


@pytest.mark.parametrize(
    "reason,end,need",
    [
        (
            "[hold:captain] hold parent of the v2 finish-first hold; open on purpose. Complete it only when "
            "approved open v2 PRs are 30 or fewer (Jack, t_bbbbbbbb). " + FUTURE,
            "Starts again when 30 or fewer approved PRs are open.",
            {"approved_max": 30},
        ),
        (
            "[hold:jack] mobile freeze until #4379 merges WAKE_WHEN=merged:cybership-io/v2#4379",
            "Starts again when #4379 merges.",
            {"prs": ["cybership-io/v2#4379"]},
        ),
        (
            "[hold:jack] mobile freeze until #4379 merges",
            "Starts again when #4379 merges.",
            {"prs": ["cybership-io/v2#4379"]},
        ),
        (
            "[hold:release] WAKE_WHEN=merged:JackRKelly/assistant#1220",
            "Starts again when JackRKelly/assistant#1220 merges.",
            {"prs": ["JackRKelly/assistant#1220"]},
        ),
        (
            "[hold:captain] WAKE_WHEN=done:t_aaaaaaaa wait for the base",
            "Starts again when \u201cBase work\u201d is done.",
            None,
        ),
        (
            "[hold:jack] Resumes only when he asks; tools/resume.sh picks up the rest. " + FUTURE,
            "Resumes only when he asks",
            None,
        ),
        (
            "[hold:engineering] Rolling report card, comments daily. Kept open on purpose until the watch is retired.",
            "Kept open on purpose until the watch is retired.",
            None,
        ),
        (
            "[hold:captain] Lift when new features land, or close once the spare floor is 0.",
            "Lift when new features land, or close once the spare floor is 0.",
            None,
        ),
        ("[hold:jack] Jack fixing it himself " + FUTURE, "Next look: Jan 10.", None),
        ("[hold:jack] Jack fixing it himself", "This card doesn't say what ends the pause.", None),
    ],
)
def test_each_end_rule(db, reason, end, need):
    add(db, "t_aaaaaaaa", "ready", "Base work")
    park(db, "hold", reason)
    hold = hold_of(db)
    assert hold["end"] == end
    assert hold.get("need") == need


def test_rule_order_reason_rules_beat_comments_beat_sentences_beat_date(db):
    park(db, "hold", "[hold:jack] Resumes only when he asks. " + FUTURE)
    assert hold_of(db)["end"] == "Resumes only when he asks."
    comment(db, "hold", "End condition: #4925 merges and the server runs a Bun deploy for 8+ hours")
    assert hold_of(db)["end"].startswith("End condition: #4925 merges")
    # A fixed-shape end in the reason wins over the comment.
    db.execute("UPDATE task_events SET payload=?", (json.dumps({"reason": "[hold:jack] WAKE_WHEN=merged:#7"}),))
    assert hold_of(db)["end"] == "Starts again when #7 merges."


def test_comment_end_uses_the_fixed_shapes_and_the_newest_comment(db):
    park(db, "hold", "[hold:jack] STOP.")
    comment(db, "hold", "End condition: approved open v2 PRs are 20 or fewer", at=PARKED + 50)
    comment(db, "hold", "The hold ends when #12 merges to dev. More text.", at=PARKED + 60)
    hold = hold_of(db)
    assert hold["end"] == "Hold ends when #12 merges to dev."
    assert hold["need"] == {"prs": ["cybership-io/v2#12"]}
    comment(db, "hold", "wait ends when the new queue is empty", at=PARKED + 70)
    assert hold_of(db)["end"] == "Wait ends when the new queue is empty"


def test_comment_from_before_the_current_park_is_ignored(db):
    park(db, "hold", "[hold:jack] STOP.")
    comment(db, "hold", "End condition: the old thing finishes", at=PARKED - 5)
    comment(db, "hold", "Condition is met", at=PARKED - 4)
    hold = hold_of(db)
    assert hold["end"] == "This card doesn't say what ends the pause."
    assert "ready" not in hold


def test_quoted_sentence_is_cleaned_and_cut_on_a_word(db):
    park(
        db,
        "hold",
        "[hold:jack] Wake when t_bbbbbbbb lands (see /Users/jack/secret.md, ping a.b@example.org) "
        "[needs-jack:x] item=0123456789abcdef https://github.com/cybership-io/v2/pull/16 " + "and more words " * 20,
    )
    end = hold_of(db)["end"]
    assert len(end) <= 161 and end.endswith("…")
    assert not re.search(r"t_bbbbbbbb|/Users|@|\[|item=|https?:|0123456789abcdef", end)
    assert end.startswith("Wake when")
    assert "#16" in end


def test_a_card_id_in_the_sentence_becomes_its_title_and_never_leaves_empty_brackets(db):
    add(db, "t_aaaaaaaa", "archived", "Spare floor")
    park(db, "hold", "[hold:captain] Lift when new features land, or close once t_aaaaaaaa is done (t_cccccccc).")
    assert hold_of(db)["end"] == "Lift when new features land, or close once Spare floor is done."


# ---- flags ----------------------------------------------------------------


def test_flag_when_every_named_card_is_done_or_archived(db):
    add(db, "t_aaaaaaaa", "done", "Base work")
    park(db, "hold", "[hold:captain] WAKE_WHEN=done:t_aaaaaaaa")
    assert hold_of(db)["ready"] == "\u201cBase work\u201d is done"
    db.execute("UPDATE tasks SET status='archived' WHERE id='t_aaaaaaaa'")
    assert "ready" in hold_of(db)
    db.execute("UPDATE tasks SET status='running' WHERE id='t_aaaaaaaa'")
    assert "ready" not in hold_of(db)


def test_flag_when_only_a_date_has_passed(db):
    park(db, "hold", "[hold:jack] paused " + PAST)
    assert hold_of(db)["ready"] == "its date, Dec 28, has passed"
    db.execute("UPDATE task_events SET payload=?", (json.dumps({"reason": "[hold:jack] paused " + FUTURE}),))
    assert "ready" not in hold_of(db)
    # A date is not the only end once the card states one.
    db.execute("UPDATE task_events SET payload=?", (json.dumps({"reason": "[hold:jack] Resumes only when he asks " + PAST}),))
    assert "ready" not in hold_of(db)


def test_date_less_than_an_hour_late_is_not_flagged(db):
    soon = time.strftime("SCHEDULED_UNTIL=%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 600))
    park(db, "hold", "[hold:jack] paused " + soon)
    assert "ready" not in hold_of(db)


@pytest.mark.parametrize(
    "note",
    [
        "Checked: the end condition is met.",
        "Hold condition has been met, so it can start.",
        "The wait is now met",
        "Conditions met: #4925 merged.",
    ],
)
def test_flag_when_the_newest_note_says_the_condition_is_met(db, note):
    park(db, "hold", "[hold:jack] STOP.")
    comment(db, "hold", note)
    assert hold_of(db)["ready"] == "a note on the card says so"


@pytest.mark.parametrize(
    "note",
    [
        "The end condition is not met.",
        "The end condition isn't met yet.",
        "Lift once the condition is met.",
        "When the wait condition is met I will tell you.",
        "If the gate is met, start it.",
        "The deadline is met.",
    ],
)
def test_met_phrasings_that_do_not_count(db, note):
    park(db, "hold", "[hold:jack] STOP.")
    comment(db, "hold", note)
    assert "ready" not in hold_of(db)


def test_a_newer_end_statement_cancels_an_older_met_note(db):
    park(db, "hold", "[hold:jack] STOP.")
    comment(db, "hold", "The end condition is met.", at=PARKED + 10)
    assert "ready" in hold_of(db)
    comment(db, "hold", "End condition: the audit finishes.", at=PARKED + 20)
    hold = hold_of(db)
    assert "ready" not in hold and hold["end"].startswith("End condition: the audit")


def test_met_note_from_before_the_park_does_not_flag(db):
    park(db, "hold", "[hold:jack] STOP.")
    comment(db, "hold", "The end condition is met.", at=PARKED - 1)
    assert "ready" not in hold_of(db)


@pytest.mark.parametrize(
    "reason",
    [
        "[hold:jack] Resume only after Jack approves the plan and t_aaaaaaaa is done.",
        "[hold:main-captain] Lifts when t_aaaaaaaa is done and Jack says go.",
        "[hold:jack] Wake when t_aaaaaaaa is done, then Captain decides.",
    ],
)
def test_a_two_part_end_is_never_flagged_by_card_status_alone(db, reason):
    add(db, "t_aaaaaaaa", "done", "Base work")
    park(db, "hold", reason)
    assert "ready" not in hold_of(db)


def test_a_one_part_sentence_end_is_flagged_once_its_card_is_done(db):
    add(db, "t_aaaaaaaa", "done", "Base work")
    park(db, "hold", "[hold:jack] Resumes when t_aaaaaaaa is done.")
    assert hold_of(db)["ready"] == "\u201cBase work\u201d is done"


def test_a_two_card_end_needs_every_card_done(db):
    add(db, "t_aaaaaaaa", "done", "Base work")
    add(db, "t_bbbbbbbb", "running", "Other work")
    park(db, "hold", "[hold:captain] Lifts when t_aaaaaaaa, t_bbbbbbbb are done.")
    assert "ready" not in hold_of(db)
    db.execute("UPDATE tasks SET status='done' WHERE id='t_bbbbbbbb'")
    assert hold_of(db)["ready"] == "\u201cBase work\u201d and \u201cOther work\u201d are done"


@pytest.mark.parametrize(
    "reason,end",
    [
        (
            "[hold:main-captain] WAKE_WHEN=ci:cybership-io/v2#12@" + "a" * 40,
            "Starts again when the tests for #12 finish.",
        ),
        ("[hold:main-captain] WAKE_WHEN=ci:", "Starts again when its automatic tests finish."),
        ("[hold:jack] WAKE_WHEN=readiness:t_aaaaaaaa", "Starts again when its readiness check passes."),
        ("[hold:jack] WAKE_WHEN=run:cybership-io/v2/123", "Starts again when a workflow run finishes."),
        ("[hold:jack] WAKE_WHEN=exited:4242@1", "Starts again when a process exits."),
        ("[hold:jack] WAKE_WHEN=frobnicate:zzz", "Waits for an event this page can't read (frobnicate)."),
    ],
)
def test_other_wake_kinds_are_named_and_never_flagged_ready(db, reason, end):
    # Even with its PR and card long done, the board cannot tell a check, run or process finished.
    add(db, "t_aaaaaaaa", "done", "Base work")
    park(db, "hold", reason + " " + PAST)
    hold = hold_of(db)
    assert hold["end"] == end
    assert "ready" not in hold
    assert "need" not in hold


def merged(*numbers):
    return {"data": {f"p{i}": {"pullRequest": {"state": "MERGED", "mergedAt": "2026-12-26T14:00:00Z"}} for i in range(len(numbers))}}


def gh_stub(payload, calls):
    def run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    return run


def test_the_3891_case_comment_names_the_pr_and_github_says_merged(db):
    park(db, "hold", "[hold:jack] STOP. Do not run anything on prod until the Bun deploy is verified.")
    comment(db, "hold", "End condition: #4925 merges and prod Server has run a Bun deploy for 8+ hours")
    hold = hold_of(db)
    assert hold["who"] == "Paused by Jack"
    assert hold["end"] == "End condition: #4925 merges and prod Server has run a Bun deploy for 8+ hours"
    assert hold["need"] == {"prs": ["cybership-io/v2#4925"]}
    assert "ready" not in hold  # the board alone cannot know the PR merged
    calls = []
    answer = holds.live_facts("default", {"hold": hold}, run=gh_stub(merged(4925), calls))
    assert answer == {"holds": {"hold": {"ready": "#4925 merged on Dec 26"}}}


def test_a_sentence_names_a_pr_only_when_it_is_about_merging(db):
    park(db, "hold", "[hold:jack] Lift when #4925 has been reviewed by Jack.")
    assert "need" not in hold_of(db)


def test_one_comment_query_for_all_hold_cards(db):
    for i in range(5):
        park(db, f"h{i}", "[hold:jack] STOP.")
        comment(db, f"h{i}", "End condition: later")
    from plugins.kanban.dashboard.blockers import read_blockers

    db.commit()
    seen = []
    db.set_trace_callback(seen.append)
    read_blockers(db, "default")
    assert sum("task_comments" in s for s in seen) == 1


def test_no_hold_means_no_comment_query(db):
    park(db, "plain", "[needs-jack:decision]", status="blocked")
    from plugins.kanban.dashboard.blockers import read_blockers

    db.commit()
    seen = []
    db.set_trace_callback(seen.append)
    read_blockers(db, "default")
    assert not any("task_comments" in s for s in seen)


# ---- live GitHub facts ------------------------------------------------------

APPROVED_HOLD = {"who": "Paused by Captain", "end": "x", "need": {"approved_max": 30}}
PR_HOLD = {"who": "Paused by Jack", "end": "x", "need": {"prs": ["cybership-io/v2#4379", "JackRKelly/assistant#7"]}}


def count(n):
    return {"data": {"approved": {"issueCount": n}}}


def test_live_number_is_shown_and_not_flagged_above_the_limit():
    calls = []
    answer = holds.live_facts("default", {"a": APPROVED_HOLD}, run=gh_stub(count(89), calls))
    assert answer == {"holds": {"a": {"now": 89}}}
    args, kwargs = calls[0]
    assert isinstance(args, list) and args[:3] == ["gh", "api", "graphql"]
    assert kwargs["timeout"] == 8 and not kwargs.get("shell")


def test_live_flag_at_and_below_the_limit():
    for now in (30, 12):
        holds._cache.clear()
        answer = holds.live_facts("default", {"a": APPROVED_HOLD}, run=gh_stub(count(now), []))
        assert answer["holds"]["a"] == {"now": now, "ready": f"{now} approved PRs are open, 30 or fewer"}


def test_live_asks_one_call_with_repo_and_number_as_variables():
    calls = []
    payload = {"data": {"p0": {"pullRequest": {"state": "OPEN", "mergedAt": None}}, "p1": {"pullRequest": {"state": "MERGED", "mergedAt": "2026-12-26T01:00:00Z"}}}}
    answer = holds.live_facts("default", {"a": PR_HOLD}, run=gh_stub(payload, calls))
    assert len(calls) == 1
    args = calls[0][0]
    query = next(a for a in args if a.startswith("query="))
    assert "4379" not in query and "JackRKelly" not in query and "$o0" in query
    # PRs go in sorted, so the assistant PR is p0.
    assert {"o0=JackRKelly", "n0=assistant", "p0=7", "o1=cybership-io", "n1=v2", "p1=4379"} <= set(args)
    assert answer == {"holds": {}}  # one of the two is still open: nothing is flagged


def test_live_flags_only_when_every_named_pr_merged():
    payload = {"data": {f"p{i}": {"pullRequest": {"state": "MERGED", "mergedAt": "2026-12-26T01:00:00Z"}} for i in range(2)}}
    answer = holds.live_facts("default", {"a": PR_HOLD}, run=gh_stub(payload, []))
    assert answer["holds"]["a"]["ready"] == "#4379 merged on Dec 26, JackRKelly/assistant#7 merged on Dec 26"


def test_no_hold_needs_github_so_no_call():
    calls = []
    plain = {"who": "Paused by Jack", "end": "x"}
    assert holds.live_facts("default", {"a": plain}, run=gh_stub(count(1), calls)) == {}
    assert holds.live_facts("default", {}, run=gh_stub(count(1), calls)) == {}
    assert calls == []


@pytest.mark.parametrize("failure", ["timeout", "exit", "json", "shape", "missing"])
def test_any_failure_shows_nothing_from_github(failure):
    def run(args, **kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired(args, 8)
        if failure == "missing":
            raise FileNotFoundError("gh")
        if failure == "exit":
            return SimpleNamespace(returncode=1, stdout=json.dumps(count(3)), stderr="HTTP 502 secret detail")
        return SimpleNamespace(returncode=0, stdout="not json" if failure == "json" else "[]", stderr="")

    assert holds.live_facts("default", {"a": APPROVED_HOLD}, run=run) == {}


def test_answer_is_kept_sixty_seconds_then_asked_again():
    calls = []
    clock = [100.0]
    run = gh_stub(count(89), calls)
    ask = lambda: holds.live_facts("default", {"a": APPROVED_HOLD}, run=run, clock=lambda: clock[0])
    ask()
    clock[0] = 159.0
    ask()
    assert len(calls) == 1
    clock[0] = 160.5
    ask()
    assert len(calls) == 2


def test_a_failed_call_is_not_kept_and_an_old_answer_is_never_served():
    calls = []
    clock = [0.0]
    ok = gh_stub(count(5), calls)
    bad = lambda args, **kw: SimpleNamespace(returncode=1, stdout="", stderr="")
    assert holds.live_facts("default", {"a": APPROVED_HOLD}, run=ok, clock=lambda: clock[0])
    clock[0] = 61.0
    assert holds.live_facts("default", {"a": APPROVED_HOLD}, run=bad, clock=lambda: clock[0]) == {}


def test_boards_do_not_share_an_answer():
    calls = []
    run = gh_stub(count(5), calls)
    holds.live_facts("one", {"a": APPROVED_HOLD}, run=run)
    holds.live_facts("two", {"a": APPROVED_HOLD}, run=run)
    assert len(calls) == 2


# ---- routes ----------------------------------------------------------------


def test_routes_hold_field_and_live_route(db, monkeypatch):
    park(db, "hold", "[hold:captain] Complete it only when approved open v2 PRs are 30 or fewer.")
    db.commit()
    calls = []
    monkeypatch.setattr(holds.subprocess, "run", gh_stub(count(89), calls))
    app = FastAPI()
    app.include_router(plugin_api.router)
    with TestClient(app) as client:
        board = client.get("/blockers?board=default").json()
        assert board["cards"]["hold"]["hold"]["need"] == {"approved_max": 30}
        live = client.get("/blockers/live?board=default")
        assert live.status_code == 200 and live.json() == {"holds": {"hold": {"now": 89}}}
        assert client.get("/blockers/live?board=../bad").status_code == 400
    assert len(calls) == 1
