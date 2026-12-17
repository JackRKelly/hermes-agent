"""Replay the two suites at cybership-io/v2#5279 through the local gh contract."""
import pytest

from hermes_cli.kanban_pr_acceptance import collect_acceptance
from tests.hermes_cli import test_kanban_pr_acceptance_no_rulesets as api

gh = api.gh

pytestmark = pytest.mark.platforms("posix")
SHA = "04ea3128d62f19faedf770d73efae43203d5e9f0"
OLD, NEW = 49677454666, 49677478285
OLDER = {"id": OLD, "name": "CI", "workflow_id": 134656756, "head_sha": SHA, "status": "completed",
         "conclusion": "cancelled", "run_number": 10, "run_attempt": 3}
NEWER = {**OLDER, "id": NEW, "conclusion": "success", "run_number": 11, "run_attempt": 2}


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
])
def test_newest_suite_decides(evaluate, old, new, expected):
    # The older workflow's job id is higher, even though the newer run was retried.
    receipt = evaluate([_job(OLD, 99, old), _job(NEW, 12, new)])
    assert receipt["classification"] == expected
    assert receipt["ok"] == (expected == "success")
    checks = {c["id"]: c for c in receipt["checks"]}
    assert checks[12]["classification"] == expected


@pytest.mark.parametrize("old", ["cancelled", "failure"])
def test_superseded_failure_stays_in_receipt(evaluate, old):
    receipt = evaluate([_job(OLD, 99, old), _job(NEW, 12, "success")])
    checks = {c["id"]: c for c in receipt["checks"]}
    assert checks[99]["classification"] == "superseded_run"
    assert checks[99]["run_id"] == OLD and checks[99]["superseded_by_run_id"] == NEW
    assert checks[99]["conclusion"] == old


def test_newer_run_pending_blocks(evaluate):
    pending = {**NEWER, "status": "in_progress", "conclusion": None}
    receipt = evaluate([_job(OLD, 99, "failure"), _job(NEW, 12, "pending")], [pending, OLDER])
    assert receipt["ok"] is False


@pytest.mark.parametrize("new_run", [
    {"status": "queued", "conclusion": None}, {"status": "in_progress", "conclusion": None},
    {"status": "completed", "conclusion": "startup_failure"}, {"status": None},
])
def test_newest_run_not_completed_keeps_older_failure(evaluate, new_run):
    # A queued/in-progress/startup_failure newest run has no jobs to answer with; a
    # passing check from another workflow must not rescue the head.
    other = {**_job(777, 7, "success"), "name": "lint"}
    other_run = {**OLDER, "id": 777, "workflow_id": 2, "run_number": 5, "conclusion": "success"}
    receipt = evaluate([_job(OLD, 99, "failure"), other], [{**NEWER, **new_run}, OLDER, other_run], 3)
    assert receipt["ok"] is False


@pytest.mark.parametrize("new", ["skipped", "neutral"])
def test_newer_skipped_job_does_not_excuse_older_failure(evaluate, new):
    # skipped/neutral is not a success; _skipped_by_filter must not launder the failure.
    assert evaluate([_job(OLD, 99, "failure"), _job(NEW, 12, new)])["ok"] is False


def test_newer_run_with_renamed_job_keeps_older_failure(evaluate):
    renamed = {**_job(NEW, 12, "success"), "name": "other"}
    assert evaluate([_job(OLD, 99, "failure"), renamed])["ok"] is False


def test_newer_run_must_cover_every_older_job(evaluate):
    # The older run also had "build" (cancelled); the newest never reported it.
    build = {**_job(OLD, 98, "cancelled"), "name": "build"}
    receipt = evaluate([_job(OLD, 99, "failure"), build, _job(NEW, 12, "success")])
    assert receipt["ok"] is False


def test_newer_run_with_unfinished_job_blocks(evaluate):
    unfinished = {**_job(NEW, 13, "pending"), "name": "x"}
    assert evaluate([_job(OLD, 99, "failure"), _job(NEW, 12, "success"), unfinished])["ok"] is False


def test_same_name_other_workflow_does_not_supersede(evaluate):
    # run_number counts per workflow file: another workflow sharing the display name
    # with a higher number must not replace this one.
    other = {**NEWER, "workflow_id": 42, "run_number": 500}
    receipt = evaluate([_job(OLD, 99, "failure"), _job(NEW, 12, "success")], [other, OLDER])
    assert receipt["classification"] == "failure"


@pytest.mark.parametrize("drop", ["run_number", "workflow_id"])
def test_missing_rank_field_keeps_failure(evaluate, drop):
    broken = {k: v for k, v in NEWER.items() if k != drop}
    assert evaluate([_job(OLD, 99, "failure"), _job(NEW, 12, "success")], [broken, OLDER])["ok"] is False


def test_attempts_of_same_run_id_are_one_run(evaluate):
    # Two rows share the newest run id (attempts 1 and 2): still one run, older run superseded.
    rows = [NEWER, {**NEWER, "run_attempt": 1}, OLDER]
    receipt = evaluate([_job(OLD, 99, "failure"), _job(NEW, 12, "success")], rows, 2)
    assert receipt["ok"] is True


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
    ([NEWER, {**OLDER, "workflow_id": 7}], 2), ([{**NEWER, "head_sha": "b" * 40}, OLDER], 2),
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


@pytest.mark.parametrize("old", ["success", "failure"])
@pytest.mark.parametrize("status", ["queued", "waiting", "in_progress", "requested", "pending", None])
def test_newer_unfinished_run_without_jobs_blocks(evaluate, old, status):
    # A run held by a concurrency group has no jobs yet: the older result must not decide.
    newer = {**NEWER, "status": status, "conclusion": None}
    receipt = evaluate([_job(OLD, 99, old)], [newer, OLDER])
    assert receipt["ok"] is False
    pending = [c for c in receipt["checks"] if c["classification"] == "pending"]
    assert [c["id"] for c in pending] == [NEW]


def test_older_pending_check_blocks_even_when_newer_run_passed(evaluate):
    # Guard: only a completed older check can be superseded.
    receipt = evaluate([_job(OLD, 99, "pending"), _job(NEW, 12, "success")])
    assert receipt["ok"] is False


@pytest.mark.parametrize("run_status,check_status,expected", [
    ("completed", "completed", True), ("queued", "completed", False), ("completed", "in_progress", False)])
def test_is_superseded_requires_completed_run_and_check(run_status, check_status, expected):
    from hermes_cli.kanban_pr_acceptance import _is_superseded
    check = {"name": "test", "status": check_status, "conclusion": "success"}
    newest = {"id": NEW, "status": run_status}
    assert _is_superseded(check, [check], newest, [], SHA) is expected
