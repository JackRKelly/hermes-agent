"""Replay the two suites at cybership-io/v2#5279 through the local gh contract."""
import pytest

from hermes_cli.kanban_pr_acceptance import collect_acceptance
from tests.hermes_cli import test_kanban_pr_acceptance_no_rulesets as api

gh = api.gh

pytestmark = pytest.mark.platforms("posix")
SHA = "04ea3128d62f19faedf770d73efae43203d5e9f0"
OLD, NEW = 49677454666, 49677478285
OLDER = {"id": OLD, "name": "CI", "head_sha": SHA, "run_number": 10, "run_attempt": 3}
NEWER = {**OLDER, "id": NEW, "run_number": 11, "run_attempt": 2}


def _job(run, job, result):
    return {**api._run(result, sha=SHA, rid=job), "check_suite": {"id": run},
            "details_url": f"https://github.com/acme/repo/actions/runs/{run}/job/{job}"}


@pytest.fixture(params=["required", "all-head"])
def evaluate(request, gh, monkeypatch):
    monkeypatch.setattr(api, "SHA", SHA)
    routes = api._routes
    protection = {"requiredStatusChecks": [{"context": "test"}]} if request.param == "required" else None

    def collect(jobs, workflows=(NEWER, OLDER), total=2, statuses=()):
        table = routes(protection=protection, runs=jobs, statuses=statuses)
        # Split suites across pages so neither page alone proves supersession.
        table[f"/actions/runs?head_sha={SHA}&per_page=100"] = api.NOT_FOUND if workflows is None else {
            "stdout": [{"total_count": total, "workflow_runs": [row]} for row in workflows]}
        monkeypatch.setattr(api, "_routes", lambda: table)
        gh()
        return collect_acceptance("acme/repo", api.PR)

    return collect


@pytest.mark.parametrize("old,new,expected", [
    ("cancelled", "success", "success"), ("failure", "success", "success"),
    ("success", "cancelled", "infra"), ("success", "failure", "failure"),
    ("failure", "pending", "pending"),
])
def test_newest_suite_decides(evaluate, old, new, expected):
    # The older workflow's job id is higher, even though the newer run was retried.
    receipt = evaluate([_job(OLD, 99, old), _job(NEW, 12, new)])
    assert receipt["classification"] == expected
    assert receipt["ok"] == (expected == "success")
    checks = {c["id"]: c for c in receipt["checks"]}
    assert checks[99]["classification"] == "superseded_run"
    assert checks[99]["run_id"] == OLD and checks[99]["conclusion"] == old
    assert checks[12]["classification"] == expected


def test_failure_inside_latest_attempt_blocks(evaluate):
    receipt = evaluate([_job(NEW, 12, "success"), _job(NEW, 13, "failure")])
    assert receipt["classification"] == "failure"


@pytest.mark.parametrize("number,winner", [(9, OLD), (10, NEW)])
def test_run_number_then_id_not_attempt(evaluate, number, winner):
    receipt = evaluate([_job(NEW, 12, "success"), _job(OLD, 99, "success")],
                       [OLDER, {**NEWER, "run_number": number}])
    assert [c["run_id"] for c in receipt["checks"] if c["classification"] == "superseded_run"] == [
        NEW if winner == OLD else OLD]


@pytest.mark.parametrize("workflows,total", [
    (None, 2), ([NEWER, OLDER], 3), ([NEWER], 1),
    ([NEWER, {**OLDER, "name": "Other"}], 2), ([{**NEWER, "head_sha": "b" * 40}, OLDER], 2),
])
def test_unproven_supersession_keeps_failure(evaluate, workflows, total):
    receipt = evaluate([_job(OLD, 99, "failure"), _job(NEW, 12, "success")], workflows, total)
    assert receipt["classification"] == "failure"


def test_old_success_cannot_supply_missing_check(evaluate):
    receipt = evaluate([_job(OLD, 99, "success")])
    assert receipt["classification"] == "missing"
    assert receipt["checks"][0]["classification"] == "superseded_run"


@pytest.mark.parametrize("change,expected", [({"app": {"id": 44}}, "failure"),
                                              ({"head_sha": "c" * 40}, "stale")])
def test_other_app_or_stale_job_is_not_filtered(evaluate, change, expected):
    receipt = evaluate([{**_job(OLD, 99, "failure"), **change}, _job(NEW, 12, "success")])
    assert receipt["classification"] == expected


def test_legacy_failure_still_blocks(evaluate):
    receipt = evaluate([_job(OLD, 99, "cancelled"), _job(NEW, 12, "success")],
                       statuses=[{"id": 4, "context": "test", "state": "failure"}])
    assert receipt["classification"] == "failure"
