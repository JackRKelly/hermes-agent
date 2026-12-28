"""``category`` on ``action_item_add`` / ``action_item_update``: stored as a card comment, never in the item.

The value is required for ``user_task`` and ``other``, optional (and checked) for the four kinds that
fix it, and written as ``[action-category] <value>`` right before the item comment. The envelope and
its binding hash must not change, so an app that ignores the comment still shows Approve.
"""
from __future__ import annotations

import pytest

from tests.tools import test_action_item_tools as shared
from tests.tools.test_action_item_tools import HEAD, MERGE, as_worker, call, card_state, make_card
from tools.action_item_kinds import category as categories
from tools.action_item_tools import ACTION_ITEM_ADD_SCHEMA

board = shared.board  # the shared temp-board fixture, assigned so a test's `board` argument is not an F811

HUMAN = {"title": "Sign in to Linear", "summary": "Linear needs a sign in only Jack can do.",
         "ask": "Sign in to Linear?", "why": "The import waits on it.", "risk": {"level": "low", "note": "No data."}}
USER_TASK = {"kind": "user_task", "payload": {"steps": ["Sign in to Linear"], "where": "linear.app"}, **HUMAN}
OTHER = {"kind": "other", "payload": {"title": "Deploy", "body": "Roll out the fix.", "links": []}, **HUMAN,
         "title": "Deploy the fix", "ask": "Deploy the fix to production?", "why": "The page is broken."}
VALUES = [("user_task", v) for v in ("in_person", "computer", "money", "merge")] + \
         [("other", v) for v in ("linkedin", "message", "money", "approval")]
ITEMS = {"user_task": USER_TASK, "other": OTHER}


def worker(monkeypatch):
    tid, run_id = make_card("engineering", claim=True)
    as_worker(monkeypatch, "engineering", tid, run_id)
    return tid


def nothing_written(tid):
    status, comments, events = card_state(tid)
    return status == "running" and comments == [] and not [e for e in events if e.kind == "blocked"]


@pytest.mark.parametrize("kind", ["user_task", "other"])
def test_category_is_required_for_user_task_and_other(board, monkeypatch, kind):
    tid = worker(monkeypatch)
    out = call("action_item_add", **ITEMS[kind])
    assert "category: required" in out["error"] and "Example: category=" in out["error"]
    assert "Nothing was written" in out["error"] and nothing_written(tid)
    for value in categories.allowed(kind):  # every allowed value comes with its meaning
        assert f"{value.value} = {value.meaning}" in out["error"]


@pytest.mark.parametrize("kind", ["user_task", "other"])
def test_a_process_with_the_older_schema_still_parks_without_a_category(board, monkeypatch, kind):
    """The tool module loads the write module on first use, so a process started before the deploy runs the new
    rule under a schema that refuses ``category``: it must park as before, not refuse both ways."""
    monkeypatch.delitem(ACTION_ITEM_ADD_SCHEMA["parameters"]["properties"], "category")
    tid = worker(monkeypatch)
    assert "unknown parameter(s): category" in call("action_item_add", **ITEMS[kind], category="money")["error"]
    out = call("action_item_add", **ITEMS[kind])
    assert out["ok"], out
    assert [c.body[:16] for c in card_state(tid)[1]] == ["[action-item:v1]"]  # no category comment


@pytest.mark.parametrize("kind, value", VALUES)
def test_each_allowed_value_is_written_as_a_comment_just_before_the_item(board, monkeypatch, kind, value):
    tid = worker(monkeypatch)
    out = call("action_item_add", **ITEMS[kind], category=value)
    assert out["ok"], out
    _, comments, _ = card_state(tid)
    assert [c.body for c in comments[:-1]] == [f"[action-category] {value}"]
    assert comments[-1].body.startswith("[action-item:v1] {") and comments[0].author == "engineering"
    assert call("action_item_get_decision", id=out["id"])["trusted_item"] is True


@pytest.mark.parametrize("kind, value", [("user_task", "linkedin"), ("user_task", "approval"),
                                         ("other", "in_person"), ("other", "computer"), ("other", "bogus"),
                                         ("user_task", 7), ("pr_merge", "message")])
def test_a_value_the_kind_does_not_allow_is_refused_and_writes_nothing(board, monkeypatch, kind, value):
    tid = worker(monkeypatch)
    base = {"user_task": USER_TASK, "other": OTHER, "pr_merge": MERGE}[kind]
    out = call("action_item_add", **base, category=value)
    assert "category:" in out["error"] and "not allowed for this kind" in out["error"]
    assert "Nothing was written" in out["error"] and nothing_written(tid)


@pytest.mark.parametrize("given", [None, "merge"])
def test_pr_merge_may_omit_its_category_or_name_the_fixed_one(board, monkeypatch, given):
    tid = worker(monkeypatch)
    out = call("action_item_add", **MERGE, **({"category": given} if given else {}))
    assert out["ok"], out
    _, comments, _ = card_state(tid)
    assert len(comments) == 1 and comments[0].body.startswith("[action-item:v1]")  # no category comment


@pytest.mark.parametrize("kind, value", [("send_email", "message"), ("send_message", "message"),
                                         ("design_decision", "decision"), ("pr_merge", "merge")])
def test_the_fixed_kinds_take_only_their_own_value_and_store_nothing(kind, value):
    assert categories.validate(kind, None, required=True) is None
    assert categories.validate(kind, value, required=True) is None
    with pytest.raises(categories.SchemaError, match="not allowed for this kind"):
        categories.validate(kind, "approval", required=True)


def test_the_stored_item_and_binding_hash_do_not_depend_on_the_category(board, monkeypatch):
    third = worker(monkeypatch)
    one = call("action_item_add", **USER_TASK, category="computer")
    fourth = worker(monkeypatch)
    two = call("action_item_add", **USER_TASK, category="in_person")
    assert one["binding_hash"] == two["binding_hash"] and one["item"] == two["item"]
    assert card_state(third)[1][-1].body == card_state(fourth)[1][-1].body


# --- update ----------------------------------------------------------------------------------------

def parked(monkeypatch, category="computer"):
    tid = worker(monkeypatch)
    out = call("action_item_add", **USER_TASK, category=category)
    assert out["ok"], out
    return tid, out["id"]


def test_update_with_other_changes_writes_the_comment_with_the_repark(board, monkeypatch):
    tid, item = parked(monkeypatch)
    out = call("action_item_update", id=item, ask="Sign in to Linear today?", category="in_person")
    assert out["ok"], out
    _, comments, _ = card_state(tid)
    assert [c.body for c in comments if c.body.startswith("[action-category]")] == \
        ["[action-category] computer", "[action-category] in_person"]
    assert comments[-2].body == "[action-category] in_person" and comments[-1].body.startswith("[action-item:v1]")


def test_update_without_category_writes_no_category_comment(board, monkeypatch):
    tid, item = parked(monkeypatch)
    out = call("action_item_update", id=item, ask="Sign in to Linear today?")
    assert out["ok"], out
    assert [c.body for c in card_state(tid)[1] if c.body.startswith("[action-category]")] == \
        ["[action-category] computer"]


def test_update_with_only_a_category_is_refused_and_the_park_stays(board, monkeypatch):
    tid, item = parked(monkeypatch)
    before = card_state(tid)
    out = call("action_item_update", id=item, category="in_person")
    assert "[action-category] in_person" in out["error"] and "Nothing was written" in out["error"]
    after = card_state(tid)
    assert after[0] == "blocked" and len(after[1]) == len(before[1]) and len(after[2]) == len(before[2])
    assert call("action_item_get_decision", id=item)["status"] == "open"  # the same id is still the open park


def test_update_refuses_a_value_the_kind_does_not_allow(board, monkeypatch):
    tid, item = parked(monkeypatch)
    before = card_state(tid)
    out = call("action_item_update", id=item, ask="Sign in to Linear today?", category="linkedin")
    assert "not allowed for this kind" in out["error"]
    assert len(card_state(tid)[1]) == len(before[1])


def test_update_of_a_fixed_kind_writes_no_category_comment(board, monkeypatch):
    tid = worker(monkeypatch)
    item = call("action_item_add", **MERGE)["id"]
    out = call("action_item_update", id=item, ask="Merge v2#4280 now?", category="merge")
    assert out["ok"], out
    assert not [c for c in card_state(tid)[1] if c.body.startswith("[action-category]")]


def test_the_tool_text_comes_from_the_table():
    from tools.action_item_tools import ACTION_ITEM_UPDATE_SCHEMA
    text = ACTION_ITEM_ADD_SCHEMA["parameters"]["properties"]["category"]["description"]
    for cat in categories.CATEGORIES:
        if set(cat.kinds) & set(categories.REQUIRED_KINDS):
            assert f"{cat.value} = {cat.meaning}" in text
    assert "category" in ACTION_ITEM_UPDATE_SCHEMA["parameters"]["properties"]
    assert HEAD  # imported fixtures stay used


# --- refusals after validation write no category comment -------------------------------------------

def category_comments(tid):
    return [c.body for c in card_state(tid)[1] if c.body.startswith("[action-category]")]


def test_an_update_whose_item_comment_already_exists_writes_no_category_comment(board, monkeypatch):
    """Changing the ask and then changing it back rebuilds an earlier item comment: a duplicate, refused
    before the write, so the category comment must not land either."""
    tid, item = parked(monkeypatch)
    second = call("action_item_update", id=item, ask="Sign in to Linear today?")
    assert second["ok"], second
    out = call("action_item_update", id=second["id"], ask=USER_TASK["ask"], category="in_person")
    assert "identical item comment already exists" in out["error"]
    assert category_comments(tid) == ["[action-category] computer"]


def test_an_update_the_park_reason_cannot_carry_writes_no_category_comment(board, monkeypatch):
    from tools import action_item_ops as ops

    def refuse(env):
        raise ops.SchemaError("the park reason cannot carry this item")

    tid, item = parked(monkeypatch)
    monkeypatch.setattr(ops, "_prepare", refuse)
    out = call("action_item_update", id=item, ask="Sign in to Linear today?", category="in_person")
    assert "cannot carry this item" in out["error"]
    assert category_comments(tid) == ["[action-category] computer"]


def test_a_failed_park_says_what_was_written(board, monkeypatch):
    from tools import action_item_ops as ops

    tid = worker(monkeypatch)
    monkeypatch.setattr(ops, "_park", lambda *args, **kwargs: None)
    out = call("action_item_add", **USER_TASK, category="computer")
    assert "the category comment and the item comment were written" in out["error"]
    assert "Nothing" not in out["error"]
    assert category_comments(tid) == ["[action-category] computer"]
    out = call("action_item_add", **MERGE)
    assert "the item comment was written" in out["error"] and "Nothing" not in out["error"]


# --- refusal text and tool text ---------------------------------------------------------------------

@pytest.mark.parametrize("kind, tie", [("user_task", "in_person wins, then money"), ("other", "money wins"),
                                       ("pr_merge", None), ("send_email", None), ("design_decision", None)])
def test_the_tie_break_is_shown_only_where_two_values_can_fit(kind, tie):
    with pytest.raises(categories.SchemaError) as refused:
        categories.validate(kind, "bogus", required=True)
    assert ("If it fits two" in str(refused.value)) == (tie is not None)
    if tie:
        assert tie in str(refused.value)


def test_the_category_tool_text_stays_small():
    import json
    from tools.action_item_tools import ACTION_ITEM_UPDATE_SCHEMA
    props = [s["parameters"]["properties"]["category"] for s in (ACTION_ITEM_ADD_SCHEMA, ACTION_ITEM_UPDATE_SCHEMA)]
    assert sum(len(json.dumps(p)) for p in props) < 900  # sent to every agent on every call


def test_a_process_without_the_tool_registered_requires_a_category(board, monkeypatch):
    from tools import action_item_ops as ops
    monkeypatch.setattr(ops.registry, "get_schema", lambda name: None)
    assert ops._category_offered() is True
    tid = worker(monkeypatch)
    with pytest.raises(categories.SchemaError, match="category: required"):  # the handler's dispatch needs the schema
        ops.add_item(dict(USER_TASK))
    assert nothing_written(tid)
