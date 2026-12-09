"""PR acceptance for a required check a workflow filter skipped.

A docs-only cybership-io/v2 PR never runs ``build`` (the workflow's change filter skips
it), so its required ``build`` is a lone ``skipped`` run. GitHub counts that as passing
and the PR stays mergeable; acceptance used to refuse it as ``infra``. A skipped run now
passes when its own check suite holds no sibling that failed, was cancelled, timed out,
needs action, is stale or is still running (a ``needs:`` skip sits beside that failure).
"""
import pytest

from hermes_cli.kanban_pr_acceptance import collect_acceptance
from tests.hermes_cli import test_kanban_pr_acceptance_no_rulesets as shared

PR, _run = shared.PR, shared._run
gh = shared.gh  # the fake-`gh`-on-PATH fixture, re-exposed so pytest finds it here

REQUIRED = {"requiredStatusChecks": [{"context": c, "app": {"databaseId": 15368}}
                                     for c in ("build", "lint", "test")]}


def _in_suite(run, suite=130566032382):
    return {**run, "check_suite": {"id": suite}}


def _docs_only_runs(**overrides):
    """The cybership-io/v2#5122 shape: one suite, build and the matrix job skipped."""
    conclusions = {"PR Preflight": "success", "lint": "success", "test": "success", "build": "skipped",
                   "test shard (${{ matrix.shard }})": "skipped", **overrides}
    return [_in_suite(_run(c, n, rid=i)) for i, (n, c) in enumerate(conclusions.items(), 1)]


@pytest.mark.platforms("posix")
def test_required_build_skipped_by_a_filter_passes_and_is_receipted_as_skipped(gh):
    gh(protection=REQUIRED, runs=_docs_only_runs())
    receipt = collect_acceptance("acme/repo", PR)
    assert receipt["ok"] and receipt["classification"] == "success"
    assert {c["name"]: c["classification"] for c in receipt["checks"]} == {
        "build": "skipped", "lint": "success", "test": "success"}


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("sibling", ["failure", "cancelled", "timed_out", "action_required", "stale"])
def test_skip_beside_an_unclean_sibling_in_the_same_suite_blocks(gh, sibling):
    # A job skipped because a `needs:` job went wrong sits next to it in its own suite.
    gh(protection=REQUIRED, runs=_docs_only_runs(**{"test shard (${{ matrix.shard }})": sibling}))
    receipt = collect_acceptance("acme/repo", PR)
    assert not receipt["ok"] and receipt["classification"] == "infra"
    assert {c["name"]: c["classification"] for c in receipt["checks"]}["build"] == "infra"


@pytest.mark.platforms("posix")
def test_skip_beside_a_still_running_sibling_blocks(gh):
    gh(protection=REQUIRED, runs=_docs_only_runs(**{"PR Preflight": "pending"}))
    receipt = collect_acceptance("acme/repo", PR)
    assert not receipt["ok"]


@pytest.mark.platforms("posix")
def test_failure_in_another_suite_does_not_block_a_skip(gh):
    other = _in_suite(_run("failure", "unrelated", rid=99), suite=7)
    gh(protection=REQUIRED, runs=[*_docs_only_runs(), other])
    assert collect_acceptance("acme/repo", PR)["ok"]


@pytest.mark.platforms("posix")
def test_skip_without_a_check_suite_fails_closed(gh):
    runs = _docs_only_runs()
    runs[3] = {k: v for k, v in runs[3].items() if k != "check_suite"}
    gh(protection=REQUIRED, runs=runs)
    receipt = collect_acceptance("acme/repo", PR)
    assert not receipt["ok"] and receipt["classification"] == "infra"


@pytest.mark.platforms("posix")
def test_lone_cancelled_required_check_blocks_even_in_a_clean_suite(gh):
    gh(protection=REQUIRED, runs=_docs_only_runs(build="cancelled"))
    receipt = collect_acceptance("acme/repo", PR)
    assert not receipt["ok"] and receipt["classification"] == "infra"


@pytest.mark.platforms("posix")
def test_neutral_gets_no_filter_pass(gh):
    gh(protection=REQUIRED, runs=_docs_only_runs(build="neutral"))
    assert not collect_acceptance("acme/repo", PR)["ok"]


@pytest.mark.platforms("posix")
def test_all_head_checks_policy_accepts_a_docs_only_head(gh):
    gh(runs=_docs_only_runs())
    receipt = collect_acceptance("acme/repo", PR)
    assert receipt["ok"] and receipt["policy"] == "all-head-checks"
    assert {c["classification"] for c in receipt["checks"]} == {"success", "skipped"}


@pytest.mark.platforms("posix")
def test_all_head_checks_policy_blocks_a_skip_beside_a_failure(gh):
    gh(runs=_docs_only_runs(lint="failure"))
    receipt = collect_acceptance("acme/repo", PR)
    assert not receipt["ok"]
    # The failed lint blocks on its own; pin the skip rule too: build must stay `infra`.
    by_name = {c["name"]: c["classification"] for c in receipt["checks"]}
    assert by_name["build"] == "infra" and by_name["lint"] == "failure"
