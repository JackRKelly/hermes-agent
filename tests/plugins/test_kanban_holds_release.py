"""Holds that wait for a release: flagged only once every named PR is on main.

Also the "Waiting for ..." end sentence and the plural "are done" line.
"""

import json
import sqlite3
import subprocess
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from plugins.kanban.dashboard import holds
from plugins.kanban.dashboard.blockers import read_blockers

PARKED = 1_000_000
SHA = "a" * 40
SHA2 = "b" * 40


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "board.db"
    kb.init_db(path)
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        yield conn
    conn.close()


@pytest.fixture(autouse=True)
def fresh_cache():
    holds._cache.clear()
    yield
    holds._cache.clear()


def park(db, key, reason, title=None):
    db.execute(
        "INSERT INTO tasks (id,title,status,created_at,workspace_kind) VALUES (?,?,?,?,?)",
        (key, title or "Build " + key, "scheduled", PARKED, "scratch"),
    )
    db.execute(
        "INSERT INTO task_events(task_id,kind,payload,created_at) VALUES (?,?,?,?)",
        (key, "scheduled", json.dumps({"reason": reason}), PARKED),
    )


def hold_of(db, key="hold"):
    return read_blockers(db, "default")["cards"][key]["hold"]


def pr_node(state="MERGED", oid=SHA):
    merged = state == "MERGED"
    return {
        "pullRequest": {
            "state": state,
            "mergedAt": "2026-12-20T10:00:00Z" if merged else None,
            "mergeCommit": {"oid": oid} if merged else None,
        }
    }


def stub(first, second, calls):
    """A `gh` that answers the PR-state query and the main-branch query separately."""

    def run(args, **kwargs):
        query = next(a for a in args if a.startswith("query="))
        calls.append((args, kwargs))
        payload = second if "compare" in query else first
        if isinstance(payload, Exception):
            raise payload
        if callable(payload):
            return payload()
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    return run


def ahead(*counts):
    ref = {f"c{i}": {"aheadBy": n} for i, n in enumerate(counts)}
    return {"data": {"repository": {"ref": ref}}}


def prs_payload(*nodes):
    return {"data": {f"p{i}": node for i, node in enumerate(nodes)}}


RELEASE = "[hold:jack] Wake after the next dev->stg->main release includes #4396."


def test_a_release_sentence_needs_main_not_a_merge(db):
    park(db, "hold", RELEASE)
    hold = hold_of(db)
    assert hold["end"] == "Wake after the next dev->stg->main release includes #4396."
    assert hold["need"] == {"release": ["cybership-io/v2#4396"]}


def test_pr_on_main_is_flagged(db):
    park(db, "hold", RELEASE)
    calls = []
    run = stub(prs_payload(pr_node()), ahead(0), calls)
    answer = holds.live_facts("default", {"hold": hold_of(db)}, run=run)
    assert answer == {"holds": {"hold": {"ready": "#4396 is in a release that is out"}}}
    assert len(calls) == 2


def test_merged_to_dev_only_is_not_flagged(db):
    park(db, "hold", RELEASE)
    run = stub(prs_payload(pr_node()), ahead(471), [])
    assert holds.live_facts("default", {"hold": hold_of(db)}, run=run) == {"holds": {}}


def test_second_call_asks_for_the_merge_commit_with_variables(db):
    park(db, "hold", RELEASE)
    calls = []
    holds.live_facts("default", {"hold": hold_of(db)}, run=stub(prs_payload(pr_node()), ahead(0), calls))
    first, second = (c[0] for c in calls)
    assert "mergeCommit" in next(a for a in first if a.startswith("query="))
    query = next(a for a in second if a.startswith("query="))
    assert "refs/heads/main" in query and "aheadBy" in query and SHA not in query
    assert f"h0={SHA}" in second and "n=v2" in second and "o=cybership-io" in second
    assert all(c[1]["timeout"] == 8 for c in calls)


def test_two_prs_are_flagged_together_and_one_on_main_is_not(db):
    park(db, "hold", "[hold:jack] Wake after the release includes #4251 and #4809.")
    nodes = prs_payload(pr_node(oid=SHA), pr_node(oid=SHA2))
    ready = holds.live_facts("default", {"hold": hold_of(db)}, run=stub(nodes, ahead(0, 0), []))
    assert ready["holds"]["hold"]["ready"] == "#4251 and #4809 are in a release that is out"
    holds._cache.clear()
    half = holds.live_facts("default", {"hold": hold_of(db)}, run=stub(nodes, ahead(0, 12), []))
    assert half == {"holds": {}}


def test_another_repository_keeps_the_merge_rule(db):
    park(db, "hold", "[hold:jack] Wake after the release merges JackRKelly/assistant#7.")
    hold = hold_of(db)
    assert hold["need"] == {"prs": ["JackRKelly/assistant#7"]}
    calls = []
    answer = holds.live_facts("default", {"hold": hold}, run=stub(prs_payload(pr_node()), ahead(9), calls))
    assert answer["holds"]["hold"]["ready"] == "JackRKelly/assistant#7 merged on Dec 20"
    assert len(calls) == 1


MIXED = "[hold:jack] Wake after the release includes #4396 and JackRKelly/assistant#7 merges."


def test_a_release_sentence_keeps_other_repos_on_the_merge_rule(db):
    park(db, "hold", MIXED)
    hold = hold_of(db)
    assert hold["need"] == {"prs": ["JackRKelly/assistant#7"], "release": ["cybership-io/v2#4396"]}
    # Query order is sorted by name: the assistant PR first, then the v2 one.
    open_other = prs_payload(pr_node("OPEN"), pr_node())
    assert holds.live_facts("default", {"hold": hold}, run=stub(open_other, ahead(0), [])) == {"holds": {}}
    holds._cache.clear()
    both = prs_payload(pr_node(), pr_node())
    answer = holds.live_facts("default", {"hold": hold}, run=stub(both, ahead(0), []))
    assert answer["holds"]["hold"]["ready"] == (
        "JackRKelly/assistant#7 merged on Dec 20; #4396 is in a release that is out"
    )
    holds._cache.clear()
    on_dev = holds.live_facts("default", {"hold": hold}, run=stub(both, ahead(5), []))
    assert on_dev == {"holds": {}}


@pytest.mark.parametrize(
    "words",
    [
        "includes #4396 and JackRKelly/assistant#7.",
        "carrying #4396 and assistant#7.",
        "includes #4396 and JackRKelly/assistant#7 lands.",
    ],
)
def test_an_open_pr_in_another_repo_blocks_the_flag_however_it_is_worded(db, words):
    park(db, "hold", "[hold:jack] Wake after the release " + words)
    hold = hold_of(db)
    assert hold["need"] == {"prs": ["JackRKelly/assistant#7"], "release": ["cybership-io/v2#4396"]}
    open_other = prs_payload(pr_node("OPEN"), pr_node())
    assert holds.live_facts("default", {"hold": hold}, run=stub(open_other, ahead(0), [])) == {"holds": {}}


def test_a_bracketed_pr_in_a_release_sentence_needs_main_too(db):
    park(db, "hold", "[hold:jack] Wake after the release merges #4251 [and #4809].")
    assert hold_of(db)["need"] == {"release": ["cybership-io/v2#4251", "cybership-io/v2#4809"]}


def test_a_release_sentence_about_another_repo_only_is_still_not_checked(db):
    park(db, "hold", "[hold:jack] Wake after the release includes JackRKelly/assistant#7.")
    assert "need" not in hold_of(db)


@pytest.mark.parametrize("words", ["includes #4396 and docs#7.", "merges #4396 and docs#7."])
def test_a_pr_whose_repo_is_unknown_means_no_check_at_all(db, words):
    park(db, "hold", "[hold:jack] Wake after the release " + words)
    assert "need" not in hold_of(db)


WAITING = "[hold:captain] Waiting for the dev->main release carrying #4251 and #4809, then #4524 merge and release"


def test_waiting_sentence_is_shown_and_open_pr_blocks_the_flag(db):
    park(db, "hold", WAITING)
    hold = hold_of(db)
    assert hold["end"] == "Waiting for the dev->main release carrying #4251 and #4809, then #4524 merge and release"
    assert hold["need"] == {"release": ["cybership-io/v2#4251", "cybership-io/v2#4809", "cybership-io/v2#4524"]}
    calls = []
    nodes = prs_payload(pr_node(), pr_node("OPEN"), pr_node(oid=SHA2))
    assert holds.live_facts("default", {"hold": hold}, run=stub(nodes, ahead(0, 0), calls)) == {"holds": {}}
    assert len(calls) == 1  # an open PR rules the hold out, so main is never asked


def test_waiting_sentence_flags_once_all_three_are_on_main(db):
    park(db, "hold", WAITING)
    nodes = prs_payload(pr_node(), pr_node(oid=SHA2), pr_node(oid="c" * 40))
    answer = holds.live_facts("default", {"hold": hold_of(db)}, run=stub(nodes, ahead(0, 0, 0), []))
    assert answer["holds"]["hold"]["ready"] == "#4251, #4809 and #4524 are in a release that is out"


@pytest.mark.parametrize("failure", ["timeout", "exit", "json", "no_ref", "no_data"])
def test_a_failing_second_call_shows_nothing_from_it(db, failure):
    park(db, "hold", RELEASE)
    second = {
        "timeout": subprocess.TimeoutExpired("gh", 8),
        "exit": lambda: SimpleNamespace(returncode=1, stdout="", stderr="HTTP 502"),
        "json": lambda: SimpleNamespace(returncode=0, stdout="nope", stderr=""),
        "no_ref": {"data": {"repository": {"ref": None}}},
        "no_data": {"data": {"repository": None}},
    }[failure]
    run = stub(prs_payload(pr_node()), second, [])
    assert holds.live_facts("default", {"hold": hold_of(db)}, run=run) == {"holds": {}}


def test_a_failing_second_call_keeps_the_first_calls_facts(db):
    park(db, "release", RELEASE)
    park(db, "plain", "[hold:jack] Wake when #7 merges")
    both = {k: hold_of(db, k) for k in ("release", "plain")}
    nodes = prs_payload(pr_node(), pr_node(oid=SHA2))  # sorted as text: p0 is #4396, p1 is #7
    run = stub(nodes, subprocess.TimeoutExpired("gh", 8), [])
    answer = holds.live_facts("default", both, run=run)
    assert set(answer["holds"]) == {"plain"}


def test_no_release_hold_means_no_second_call(db):
    park(db, "hold", "[hold:jack] Wake when #7 merges")
    calls = []
    holds.live_facts("default", {"hold": hold_of(db)}, run=stub(prs_payload(pr_node()), ahead(0), calls))
    assert len(calls) == 1


def test_both_calls_are_kept_sixty_seconds(db):
    park(db, "hold", RELEASE)
    hold = {"hold": hold_of(db)}
    calls = []
    clock = [10.0]
    run = stub(prs_payload(pr_node()), ahead(0), calls)
    for at in (10.0, 69.0):
        clock[0] = at
        assert holds.live_facts("default", hold, run=run, clock=lambda: clock[0])["holds"]
    assert len(calls) == 2
    clock[0] = 71.0
    holds.live_facts("default", hold, run=run, clock=lambda: clock[0])
    assert len(calls) == 4


def test_a_failed_second_call_is_asked_again_not_kept(db):
    park(db, "hold", RELEASE)
    hold = {"hold": hold_of(db)}
    calls = []
    holds.live_facts("default", hold, run=stub(prs_payload(pr_node()), subprocess.TimeoutExpired("gh", 8), calls))
    answer = holds.live_facts("default", hold, run=stub(prs_payload(pr_node()), ahead(0), calls))
    assert answer["holds"]["hold"]["ready"] == "#4396 is in a release that is out"


@pytest.mark.parametrize(
    "reason,end",
    [
        # Each earlier rule wins over "waiting for".
        ("[hold:jack] Wake when the queue is empty. Waiting for Anurag.", "Wake when the queue is empty."),
        ("[hold:jack] Waiting for Anurag. WAKE_WHEN=merged:#7", "Starts again when #7 merges."),
        ("[hold:jack] Waiting for Anurag. SCHEDULED_UNTIL=2099-01-10T00:00:00Z", "Next look: Jan 10."),
        ("[hold:jack] Waiting for Anurag to reply", "Waiting for Anurag to reply"),
        ("[hold:jack] Jack fixing it", "This card doesn't say what ends the pause."),
    ],
)
def test_waiting_for_comes_after_every_earlier_rule(db, reason, end):
    park(db, "hold", reason)
    assert hold_of(db)["end"] == end


@pytest.mark.parametrize("phrase", ["Waiting for", "waits for", "Waiting until"])
def test_each_waiting_phrase_is_shown(db, phrase):
    park(db, "hold", f"[hold:apple-support] {phrase} Apple to answer")
    assert hold_of(db)["end"] == f"{phrase} Apple to answer"


def test_several_finished_cards_read_are_done(db):
    for key in ("t_aaaaaaaa", "t_bbbbbbbb"):
        db.execute(
            "INSERT INTO tasks (id,title,status,created_at,workspace_kind) VALUES (?,?,?,?,?)",
            (key, "Work " + key[-1], "done", PARKED, "scratch"),
        )
    park(db, "hold", "[hold:jack] Wake after t_aaaaaaaa done.")
    assert hold_of(db)["ready"] == "\u201cWork a\u201d is done"
    db.execute("UPDATE task_events SET payload=?", (json.dumps({"reason": "[hold:jack] Wake after t_aaaaaaaa t_bbbbbbbb done."}),))
    assert hold_of(db)["ready"] == "\u201cWork a\u201d and \u201cWork b\u201d are done"
