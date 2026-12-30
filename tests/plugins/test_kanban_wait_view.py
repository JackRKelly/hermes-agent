"""The blocking page's words and counts, run from the real dashboard bundle under node."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from plugins.kanban.dashboard import blockers

pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="node not available")

ROOT = Path(__file__).resolve().parents[2] / "plugins" / "kanban" / "dashboard"
BUNDLE = ROOT / "dist" / "index.js"
PROBE = Path(__file__).parent / "fixtures" / "kanban_wait_probe.js"
BANNED = re.compile(r"downstream|impact|dependenc|blast radius|blocks \d|\bblocks\b", re.IGNORECASE)


def probe(case, payload):
    done = subprocess.run(
        [shutil.which("node"), str(PROBE), str(BUNDLE), case],
        input=json.dumps(payload), capture_output=True, text=True, timeout=30, check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def card(key, status="todo", group="Waiting on another card", assignee="x", **extra):
    return dict(id=key, title="Card " + key, assignee=assignee, status=status, group=group,
                reason="r", links=[], radius=0, root=False, component=0, layer=0, order=0, **extra)


def board(cards, edges):
    return dict(cards={c["id"]: c for c in cards}, edges=edges)


def groups(data, **options):
    return probe("groups", dict(data=data, options=options))


def reach(edges, starts, cards):
    return probe("reach", dict(edges=edges, starts=starts, cards={c["id"]: c for c in cards}))


def holds(*ids, status="scheduled"):
    return [card(i, status, "Holds") for i in ids]


def test_two_group_cards_sharing_a_child_count_it_once():
    cards = holds("a", "b") + [card("c"), card("d")]
    data = board(cards, [["a", "c"], ["b", "c"], ["b", "d"]])
    group = groups(data)["groups"][0]
    assert (group["key"], group["size"], group["others"]) == ("Holds", 2, 2)
    assert group["text"] == {"head": "On hold: 2 cards.", "wait": "2 other cards are waiting for these."}


def test_a_group_card_behind_another_group_card_is_not_other():
    cards = holds("a", "b") + [card("c")]
    data = board(cards, [["a", "b"], ["b", "c"]])
    assert groups(data)["groups"][0]["others"] == 1


def test_a_cycle_ends_and_does_not_count_its_own_start():
    cards = holds("a") + [card("c"), card("d")]
    data = board(cards, [["a", "c"], ["c", "d"], ["d", "a"], ["d", "c"]])
    assert groups(data)["groups"][0]["others"] == 2
    assert reach(data["edges"], ["c"], cards) == ["a", "d"]


def test_a_running_card_between_two_waiting_ones_is_passed_through_not_counted():
    cards = holds("a") + [card("r", "running", "Other"), card("c")]
    data = board(cards, [["a", "r"], ["r", "c"]])
    out = groups(data)
    assert out["groups"][0]["others"] == 1
    assert out["reach"]["a"] == ["c"]
    assert [g["key"] for g in out["groups"]] == ["Holds", "Waiting on another card"]


def test_a_filtered_out_card_still_counts_when_the_walk_passes_it():
    # The assignee filter hides m, but the board's links still run a -> m -> c.
    cards = [card("a", "scheduled", "Holds", assignee="x"), card("m", assignee="y"), card("c", assignee="y")]
    data = board(cards, [["a", "m"], ["m", "c"]])
    assert groups(data)["groups"][0]["others"] == 2
    mine = groups(data, owner="x")
    assert [g["key"] for g in mine["groups"]] == ["Holds"]
    assert mine["groups"][0]["others"] == 2
    theirs = groups(data, owner="y")
    assert [(g["key"], g["size"], g["others"]) for g in theirs["groups"]] == [("Waiting on another card", 2, 0)]


def test_a_status_filter_changes_the_group_set_and_not_the_walk():
    cards = [card("a", "scheduled", "Holds"), card("c", "todo"), card("d", "ready", "Ready to start")]
    data = board(cards, [["a", "c"], ["a", "d"]])
    out = groups(data, statuses=["scheduled"])
    assert [(g["key"], g["others"]) for g in out["groups"]] == [("Holds", 2)]


def test_expanded_list_is_exactly_what_the_number_counts():
    cards = holds("a") + [card("r", "running", "Other")] + [card(k) for k in "cde"]
    data = board(cards, [["a", "r"], ["r", "c"], ["a", "d"], ["d", "e"], ["c", "e"]])
    assert groups(data)["reach"]["a"] == ["c", "d", "e"]
    texts = probe("text", dict(data=data, options=dict(openAll=True)))
    assert "3 cards are waiting for this" in texts
    # Card a's list is its three cards; the running card is in none of the lists.
    start = texts.index("3 cards are waiting for this")
    listed = [t for t in texts[start : start + 12] if t.startswith("Card ")]
    assert listed[:3] == ["Card d", "Card c", "Card e"] or sorted(listed[:3]) == ["Card c", "Card d", "Card e"]
    assert "Card r" not in listed[:3]


def test_groups_sort_by_cards_waiting_then_by_size():
    cards = (
        holds("h1", "h2")
        + [card("j", "blocked", "Waiting on Jack"), card("k", "blocked", "Waiting on Jack")]
        + [card("w", "blocked", "Captain triage"), card("x1"), card("x2"), card("x3")]
    )
    data = board(cards, [["w", "x1"], ["w", "x2"], ["w", "x3"], ["h1", "x1"]])
    order = [(g["key"], g["others"], g["size"]) for g in groups(data)["groups"]]
    assert order[0][:2] == ("Captain triage", 3)
    assert order[1][:2] == ("Holds", 1)
    # Equal "others": the bigger group goes first.
    assert [o[0] for o in order[2:]] == ["Waiting on another card", "Waiting on Jack"]
    assert order[2][2] > order[3][2]


@pytest.mark.parametrize(
    "n,sentence,short",
    [
        (0, "", ""),
        (1, "1 card is waiting for this", "1 card waiting"),
        (142, "142 cards are waiting for this", "142 cards waiting"),
        (1200, "1,200 cards are waiting for this", "1,200 cards waiting"),
    ],
)
def test_card_sentences(n, sentence, short):
    assert probe("sentences", dict(numbers=[n])) == [[sentence, short]]


@pytest.mark.parametrize(
    "row,expected",
    [
        (["On hold", 24, 150], ("On hold: 24 cards.", "150 other cards are waiting for these.")),
        (["On hold", 1, 3], ("On hold: 1 card.", "3 other cards are waiting for it.")),
        (["On hold", 1, 1], ("On hold: 1 card.", "1 other card is waiting for it.")),
        (["On hold", 5, 0], ("On hold: 5 cards.", "No other cards are waiting for these.")),
        (["On hold", 1, 0], ("On hold: 1 card.", "No other cards are waiting for it.")),
    ],
)
def test_group_row_text(row, expected):
    [text] = probe("groupText", dict(rows=[row]))
    assert (text["head"], text["wait"]) == expected


def test_a_card_that_waits_for_nothing_says_nothing_and_a_map_node_uses_the_short_form():
    cards = holds("a") + [card("c")]
    data = board(cards, [["a", "c"]])
    data["cards"]["a"]["root"] = True
    texts = probe("text", dict(data=data, options=dict(openAll=True)))
    assert "1 card waiting" in texts
    assert "Card a · Scheduled · 1 card is waiting for this" in texts  # title and aria-label
    assert not any(t.startswith("0 card") or "0 cards" in t for t in texts)
    assert "Card c · To do" in texts


def test_rendered_view_has_no_banned_word_and_the_new_headings():
    cards = holds("a", "b") + [card("r", "running", "Other"), card("c"), card("d", "blocked", "Waiting on Jack")]
    cards[0]["hold"] = dict(who="Paused by Jack", end="Starts again when #4925 merges.", ready="#4925 merged on Dec 26")
    data = board(cards, [["a", "r"], ["r", "c"], ["b", "d"]])
    texts = probe("text", dict(data=data, options=dict(openAll=True), selected="c"))
    joined = "\n".join(texts)
    assert not BANNED.search(joined), BANNED.search(joined)
    assert "Map of waiting cards" in texts
    assert "Arrows point to the card that is waiting. A ring marks a card that holds up others and waits for nothing itself." in texts
    assert not any("Totals add up" in t for t in texts)
    assert "May be ready to start: #4925 merged on Dec 26" in texts
    assert " 1 may be ready to start." in texts


def test_every_group_blockers_can_return_has_a_name_and_a_line():
    keys = blockers_group_keys()
    table = probe("table", {})
    assert keys <= set(table), keys - set(table)
    for key in keys:
        name, line = table[key]
        assert name and line


def blockers_group_keys():
    """Drive `_classify` with one real-shaped reason per rule and collect the groups it returns."""
    now = 2_000_000_000
    base = dict(status="blocked", block_kind=None, consecutive_failures=0, since=now, id="t_00000000", title="T")
    cases = [
        ("[needs-attention]", {}), ("", dict(consecutive_failures=1)), ("[needs-jack:decision]", {}),
        ("WAKE_WHEN=ci:cybership-io/v2#1@" + "a" * 40, {}), ("WAKE_WHEN=merged:org/r#1", {}),
        ("migration-order", {}), ("[hold:jack]", {}), ("mobile freeze", {}),
        ("WAKE_WHEN=done:t_11111111", {}), ("[captain:x]", {}), ("SCHEDULED_UNTIL=2099-01-01T00:00:00Z", {}),
        ("", dict(status="ready")), ("something else", {}),
    ]
    keys = set()
    for reason, extra in cases:
        row = {**base, **extra}
        keys.add(blockers._classify(row, reason, [], {"t_11111111": "P"}, "", None, now)[0])
    return keys


def test_unknown_key_shows_its_own_name_and_no_line():
    assert probe("info", dict(keys=["Brand new group"])) == [{"name": "Brand new group", "line": ""}]


def test_groups_without_the_new_fields_and_without_live_still_render():
    # Old API: no `hold` field, and the live route answered nothing.
    cards = holds("a") + [card("c")]
    data = board(cards, [["a", "c"]])
    for live in (None, {}, {"holds": {}}):
        texts = probe("text", dict(data=data, options=dict(openAll=True), live=live))
        assert "On hold: 1 card." in texts and "Held for Jack" not in texts


@pytest.mark.parametrize("mode,value,expected", [("reject", None, None), ("throw", None, None), ("ok", None, None), ("ok", "text", None), ("ok", {"holds": {}}, {"holds": {}})])
def test_live_route_failure_or_404_gives_nothing_and_never_raises(mode, value, expected):
    assert probe("live", dict(mode=mode, value=value)) == expected


def test_live_number_and_flag_are_added_to_the_hold_line():
    hold = dict(who="Paused by Captain", end="Starts again when 30 or fewer approved PRs are open.")
    live = {"holds": {"a": {"now": 89}}}
    view = probe("hold", dict(card=dict(id="a", hold=hold), live=live))
    assert view["end"] == "Starts again when 30 or fewer approved PRs are open. Now: 89."
    flagged = probe("hold", dict(card=dict(id="a", hold=hold), live={"holds": {"a": {"now": 12, "ready": "12 approved PRs are open, 30 or fewer"}}}))
    assert flagged["ready"].startswith("12 approved")
    assert probe("hold", dict(card=dict(id="a"), live=live)) is None


def test_flagged_holds_come_first_and_the_group_row_counts_them():
    cards = holds("a", "b", "c")
    cards[2]["hold"] = dict(who="Paused by Jack", end="x", ready="its date, Dec 28, has passed")
    cards[1]["hold"] = dict(who="Paused by Jack", end="y")
    data = board(cards, [])
    group = groups(data)["groups"][0]
    assert group["ids"][0] == "c" and group["ready"] == 1
    live = {"holds": {"b": {"ready": "#9 merged on Dec 26"}}}
    group = probe("groups", dict(data=data, live=live, options={}))["groups"][0]
    assert group["ready"] == 2 and set(group["ids"][:2]) == {"b", "c"}


def test_a_hold_in_another_group_keeps_that_groups_own_line():
    cards = [card("a", "scheduled", "Waiting on CI")]
    cards[0]["reason"] = "Checks for #12"
    cards[0]["hold"] = dict(who="Paused by Captain", end="Starts again when the tests for #12 finish.")
    texts = probe("text", dict(data=board(cards, []), options=dict(openAll=True)))
    assert texts.index("Checks for #12") < texts.index("Paused by Captain")
    # In the Holds group the old "Held for ..." line is replaced, not repeated.
    held = [card("h", "scheduled", "Holds")]
    held[0]["reason"] = "Held for Captain"
    held[0]["hold"] = dict(who="Paused by Captain", end="x")
    assert "Held for Captain" not in probe("text", dict(data=board(held, []), options=dict(openAll=True)))


def test_html_in_a_title_or_hold_end_stays_text():
    cards = holds("a")
    cards[0]["title"] = "<img src=x onerror=alert(1)> job"
    cards[0]["hold"] = dict(who="Paused by Jack", end="Wake when <script>alert(1)</script> lands.")
    texts = probe("text", dict(data=board(cards, []), options=dict(openAll=True)))
    # Every string is a React text child (never markup), so the browser shows it literally.
    assert "<img src=x onerror=alert(1)> job" in texts
    assert "Wake when <script>alert(1)</script> lands." in texts
