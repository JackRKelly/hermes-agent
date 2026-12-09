"""pr_merge ``admin`` is a function of GitHub's merge state only, never of CI checks.

Regression: the promotion cybership-io/v2#5046 has one red NON-required check, so the add side bound
``admin=false`` while the monitor computed true, and every park drifted.
"""
from __future__ import annotations

import pytest

from tools.action_item_kinds import SchemaError
from tools.action_item_kinds import pr_merge
from tools.action_item_kinds.pr_merge import admin_need, needs_admin
from tests.tools.test_action_item_kinds import FakePR, build

AGENT = {"repo": "cybership-io/v2", "number": 5046, "head_sha": "a" * 40}


@pytest.mark.parametrize("decision, state, mergeable, expected", [
    ("REVIEW_REQUIRED", "BLOCKED", "MERGEABLE", True),
    ("APPROVED", "BLOCKED", "MERGEABLE", False),
    ("CHANGES_REQUESTED", "BLOCKED", "MERGEABLE", False),
    ("", "BLOCKED", "MERGEABLE", False),
    ("REVIEW_REQUIRED", "CLEAN", "MERGEABLE", False),
    ("REVIEW_REQUIRED", "BEHIND", "MERGEABLE", False),
    ("REVIEW_REQUIRED", "DIRTY", "MERGEABLE", False),
    ("REVIEW_REQUIRED", "BLOCKED", "CONFLICTING", False),
])
def test_admin_need_matrix(decision, state, mergeable, expected):
    assert admin_need(decision, state, mergeable) is expected


@pytest.mark.parametrize("checks", [
    {"total": 4, "green": 3, "pending": 0, "red": 1},  # the #5046 shape: one red non-required check
    {"total": 4, "green": 3, "pending": 1, "red": 0},  # a re-run in flight
])
def test_checks_never_influence_the_admin_need(checks):
    pr = FakePR(checks=checks).github_pr("cybership-io/v2", 5046)
    assert needs_admin(pr) is True


def test_enrich_binds_admin_on_the_5046_shape():
    sources = FakePR(checks={"total": 4, "green": 3, "pending": 0, "red": 1})
    assert build("pr_merge", AGENT, sources)["payload"]["admin"] is True


class Recomputing(FakePR):
    """Reports UNKNOWN mergeability for the first ``unknown_reads`` reads, like GitHub mid-compute."""

    def __init__(self, unknown_reads: int, **overrides):
        super().__init__(**overrides)
        self.unknown_reads = unknown_reads
        self.reads = 0

    def github_pr(self, repo, number):
        self.reads += 1
        pr = dict(self.pr)
        if self.reads <= self.unknown_reads:
            pr.update(mergeable="UNKNOWN", merge_state="UNKNOWN")
        return pr


@pytest.fixture
def no_wait(monkeypatch):
    waits = []
    monkeypatch.setattr(pr_merge.time, "sleep", waits.append)
    return waits


def test_enrich_refuses_when_github_is_still_computing(no_wait):
    sources = Recomputing(unknown_reads=2)
    with pytest.raises(SchemaError, match=r"still computing mergeability for cybership-io/v2#5046.*again in a minute"):
        build("pr_merge", AGENT, sources)
    assert sources.reads == 2 and no_wait == [3]


def test_enrich_rereads_once_when_mergeability_was_unknown(no_wait):
    sources = Recomputing(unknown_reads=1)
    assert build("pr_merge", AGENT, sources)["payload"]["admin"] is True
    assert sources.reads == 2 and no_wait == [3]


def test_enrich_does_not_wait_when_mergeability_is_known(no_wait):
    sources = Recomputing(unknown_reads=0)
    build("pr_merge", AGENT, sources)
    assert sources.reads == 1 and no_wait == []
