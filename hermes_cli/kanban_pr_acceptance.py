"""Exact-head GitHub acceptance for explicitly declared PR tasks.

Network work happens outside SQLite transactions. The lifecycle owner persists
receipts only after rechecking the captured run/status/contract under its lock.

``gh`` runs as the card's assignee profile (``profile_home``) when that profile
has a GitHub login of its own: :func:`_gh_env` resolves its credentials/config
for the subprocess, because a multi-profile host's default ``gh`` login cannot
read another org's private repos (#122689). A routed assignee profile with no
GitHub login of its own falls back to the completing process's ambient ``gh``
login, which is enough for the read-only GET/GraphQL queries acceptance makes
(Jack approved, t_ed1f2df8). Unassigned cards use the ambient login; an
assignee whose profile cannot be resolved is ``auth``, never the ambient login.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from urllib.parse import quote

_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_PR = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)")


def validate_contract(value: str | None) -> str:
    if value is None or value == "local-only":
        return "local-only"
    if not isinstance(value, str) or not (_REPO.fullmatch(value) or _PR.fullmatch(value)):
        raise ValueError("completion_contract must be local-only, OWNER/REPO, or an exact GitHub PR URL")
    return value


def _api(endpoint: str, *, query: str | None = None, paginate: bool = False,
         profile_home: str | None = None):
    command = ["gh", "api", endpoint, "--hostname", "github.com"]
    if query is not None:
        command += ["-f", "query=" + query]
    if paginate:
        command += ["--paginate", "--slurp"]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=30,
                                check=True, env=_gh_env(profile_home))
    except subprocess.CalledProcessError as exc:
        # 401/403/404 = the login cannot see this repository (wrong profile identity
        # or missing grant), not a transient API failure. Persist only the status
        # code + endpoint, never gh's stderr (credentials/host details).
        denied = re.search(r"HTTP (40[134])", exc.stderr or "")
        if denied:
            raise _GateAuthError(f"HTTP {denied[1]} on {endpoint.split('?')[0]}", status=int(denied[1])) from None
        if exc.returncode == 4:  # gh's authentication-required exit: no login in this env at all
            raise _GateAuthError(f"gh has no login for {endpoint.split('?')[0]}") from None
        raise
    value = json.loads(result.stdout)
    if isinstance(value, dict) and value.get("errors"):
        raise ValueError("GitHub returned incomplete GraphQL evidence")
    return value


class _GateAuthError(RuntimeError):
    """gh was refused at HTTP 401/403/404 (or GraphQL returned no repository):
    the login gh used (the profile's own, or the ambient one it fell back to)
    cannot see the repo — an identity problem to fix, not an infrastructure
    blip to retry."""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


def _gh_env(profile_home: str | None) -> dict[str, str] | None:
    """Child env for ``gh``: the card's profile identity when it has a GitHub login.

    The completion boundary runs in the worker (assignee), the CLI, or a
    reviewer/dispatcher turn, so an ambient ``gh`` login is whichever process
    happened to call it (#122689). ``served_profile_child_env(inherit_credentials=True)``
    is the seam for "this child acts for that profile": it scrubs the launch
    profile's credential residue and overlays the target profile's own
    ``GH_TOKEN``/``GH_CONFIG_DIR`` (its ``.env`` + external secret sources).
    A routed profile that ends up with none of ``GH_TOKEN``/``GITHUB_TOKEN``/
    ``GH_CONFIG_DIR`` gets the ambient env instead (the read-only fallback
    below). ``None`` keeps the ambient env — unassigned cards behave exactly
    as before.
    """
    if not profile_home:
        return None
    from tools.environments.local import _is_routed_home, hermes_subprocess_env, served_profile_child_env
    base = hermes_subprocess_env(inherit_credentials=True)
    ambient = dict(base)
    routed = _is_routed_home(profile_home)
    if routed:
        # gh's config dir decides which login `gh api` uses, yet it is a path, not a
        # credential, so no scrub list sees it; the target's own value is overlaid from its .env.
        base.pop("GH_CONFIG_DIR", None)
    env = served_profile_child_env(base=base, target_home=profile_home, inherit_credentials=True)
    if routed and not (env.keys() & {"GH_TOKEN", "GITHUB_TOKEN", "GH_CONFIG_DIR"}):
        # The routed profile has no GitHub login of its own (crew profiles carry none; their
        # workers pass only because the profile home is the process home). Acceptance only
        # issues read-only GET/GraphQL queries, and Jack approved (t_ed1f2df8) the completing
        # process's own gh login for these reads. A profile that has a login of its own still
        # wins above (#122689); with no ambient login either, gh exits 4 -> `auth`.
        return ambient
    return env


def _assignee_profile_home(assignee: str | None) -> str | None:
    """Home whose ``gh`` login reads the contract repo — the assignee's, resolved
    exactly as the dispatcher resolves the worker's home — or None (unassigned) so the
    ambient login is used. A resolved routed profile with no GitHub login of its own
    still reads with the ambient login (see :func:`_gh_env`). An assigned card whose
    profile cannot be resolved is an identity failure (``auth``), never a silent
    fall-through to the ambient login."""
    if not assignee:
        return None
    from hermes_cli.profiles import normalize_profile_name, resolve_profile_env
    try:
        return resolve_profile_env(normalize_profile_name(assignee))
    except (FileNotFoundError, ValueError):
        raise _GateAuthError(f"assignee profile {assignee!r} cannot be resolved") from None


def collect_acceptance(contract: str, published_pr: str | None,
                       assignee: str | None = None) -> dict:
    receipt = {"ok": False, "classification": "missing", "head_sha": None,
               "pr_url": published_pr, "checks": [],
               "recovery": "Fix required failures, rerun infrastructure checks or wait, then retry completion. "
                           "Use kanban_block if human input is needed; receipts remain on the task event log."}
    try:
        profile_home = _assignee_profile_home(assignee)
        declared = _PR.fullmatch(contract)
        url = contract if declared else published_pr
        match = _PR.fullmatch(url or "")
        if not match or (not declared and match[1] != contract) or (declared and published_pr and published_pr != contract):
            receipt["detail"] = "Supply metadata.published_pr matching the persisted completion contract."
            return receipt
        repo, number = match[1], int(match[2])
        receipt["pr_url"] = url
        owner, name = repo.split("/")
        query = f'{{repository(owner:{json.dumps(owner)},name:{json.dumps(name)}){{pullRequest(number:{number:d}){{headRefOid baseRefName state\n            baseRef{{branchProtectionRule{{requiredStatusChecks{{context app{{databaseId}}}}}}}}}}}}}}'
        repository = _api("graphql", query=query, profile_home=profile_home)["data"]["repository"]
        if repository is None:
            # A private repo the login cannot read resolves to null, not an error.
            raise _GateAuthError(f"HTTP 404 on graphql {repo}")
        pr = repository["pullRequest"]
        sha, branch = pr["headRefOid"], pr["baseRefName"]
        receipt["head_sha"] = sha
        if not re.fullmatch(r"[0-9a-f]{40}", sha) or pr["state"] not in {"OPEN", "MERGED"}:
            raise ValueError("PR is closed or current head is unavailable")
        protection = (pr.get("baseRef") or {}).get("branchProtectionRule") or {}
        required = {(r["context"], (r.get("app") or {}).get("databaseId")) for r in protection.get("requiredStatusChecks", [])}
        required |= _ruleset_required_checks(repo, branch, profile_home)
        receipt["required"] = [{"context": c, "app_id": a} for c, a in sorted(required, key=str)]
        pages = _api(f"repos/{repo}/commits/{sha}/check-runs?per_page=100&filter=latest",
                     paginate=True, profile_home=profile_home)
        runs = [run for page in pages for run in page["check_runs"]]
        if len({r["id"] for r in runs}) != pages[0]["total_count"]:
            raise ValueError("Incomplete check-run pagination")
        statuses = [{**s, "sha": sha} for page in _api(f"repos/{repo}/commits/{sha}/statuses?per_page=100",
                                                       paginate=True, profile_home=profile_home) for s in page]
        runs, run_blockers = _current_checks(repo, sha, profile_home, runs, receipt)
        if required:
            outcomes = _required_outcomes(required, runs, statuses, sha, receipt)
        else:
            # Nothing is configured as required (no rulesets, no classic protection, or a
            # private free-plan repo where neither exists): every check GitHub reports at
            # the exact head must pass instead.
            receipt["policy"] = "all-head-checks"
            outcomes = _all_head_outcomes(runs, statuses, sha, receipt)
            if not outcomes and not _has_active_workflows(repo, sha, profile_home):
                outcomes = ["success"]
                receipt["detail"] = "No required checks, no checks at the exact head, and no enabled workflow in the head commit."
            elif not outcomes:
                receipt["detail"] = ("No checks reported at the exact head yet, but an enabled workflow exists in the head commit; "
                                     "wait for CI, then retry completion.")
        # An unanswered workflow is not a check context that
        # the required-name filter can discard.
        outcomes = run_blockers + outcomes
        # Re-read after all pages: old-head successes are never transferable.
        current = _api(f"repos/{repo}/pulls/{number}", profile_home=profile_home)
        if current["head"]["sha"] != sha or current["base"]["ref"] != branch or (current["state"] == "closed" and not current.get("merged")):
            receipt.update(classification="stale", detail="PR head/base changed while collecting evidence; retry.")
            return receipt
        receipt["classification"] = next((x for x in outcomes if x not in _PASSING), "missing" if not outcomes else "success")
        receipt["ok"] = receipt["classification"] == "success"
        return receipt
    except _GateAuthError as exc:
        login = f"assignee profile {assignee!r}'s gh login" if assignee else "the ambient gh login"
        receipt.update(classification="auth",
                       detail=f"GitHub refused the acceptance read ({exc}) as {login}; "
                              "fix that profile's GitHub credentials/access to the repository, then retry completion.")
        return receipt
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, IndexError):
        # Never persist gh stderr (credentials/host details); the failed phase is actionable.
        receipt.update(classification="infra", detail="GitHub acceptance evidence unavailable or incomplete; check gh authentication/API access and retry.")
        return receipt


def _ruleset_required_checks(repo: str, branch: str, profile_home: str | None) -> set:
    """Required contexts from the rulesets active on ``branch``.

    The REST rules endpoint is a paid feature on private repositories: a free-plan
    private repo answers 403 ("Upgrade to GitHub Pro") or 404 even to its owner. The
    repository itself was already readable (GraphQL), so that refusal is about the
    endpoint, not the login. It counts as "no rulesets" only once GraphQL, which still
    lists rulesets on those plans, confirms the repository has none; a repo with
    rulesets we cannot evaluate keeps the original refusal (fail closed).
    """
    try:
        pages = _api(f"repos/{repo}/rules/branches/{quote(branch, safe='')}?per_page=100",
                     paginate=True, profile_home=profile_home)
    except _GateAuthError as exc:
        if exc.status not in (403, 404):
            raise
        owner, name = repo.split("/")
        query = (f'{{repository(owner:{json.dumps(owner)},name:{json.dumps(name)})'
                 '{rulesets(first:1,includeParents:true){totalCount}}}')
        repository = _api("graphql", query=query, profile_home=profile_home)["data"]["repository"]
        if repository is None or repository["rulesets"]["totalCount"] != 0:
            raise
        return set()
    return {(r["context"], r.get("integration_id"))
            for page in pages for rule in page if rule["type"] == "required_status_checks"
            for r in rule["parameters"]["required_status_checks"]}


#: Check runs created by GitHub Actions carry this app id; other apps control their own URLs.
_GITHUB_ACTIONS_APP_ID = 15368


def _superseding_runs(repo: str, sha: str, profile_home: str | None) -> dict[int, dict]:
    """Map each workflow run at ``sha`` that a newer run of the SAME workflow replaced
    to that newest run's listing row.

    ``run_number`` counts per workflow file, so runs are only ever compared inside one
    ``workflow_id`` (never by display name). Newest = highest (run_number, id, attempt).
    Raises ``ValueError`` when the listing is incomplete or a rank/workflow id is
    missing or not a positive int: the caller then keeps every check (fail closed).
    """
    pages = _api(f"repos/{repo}/actions/runs?head_sha={sha}&per_page=100",
                 paginate=True, profile_home=profile_home)
    workflows = [row for page in pages for row in page["workflow_runs"]]
    count = len({w["id"] for w in workflows})
    if not pages or any(page["total_count"] != count for page in pages):
        raise ValueError("Incomplete workflow-run pagination")
    newest: dict[int, tuple[tuple[int, int, int], dict]] = {}
    ids_by_workflow: dict[int, set[int]] = {}
    for row in workflows:
        if row["head_sha"] != sha:
            continue
        # Job ids can increase during a retry of an OLD run. Attempts share a run id.
        rank = (row["run_number"], row["id"], row.get("run_attempt", 1))
        workflow_id = row["workflow_id"]
        if not all(type(n) is int and n > 0 for n in (*rank, workflow_id)):
            raise ValueError("Invalid workflow run rank")
        ids_by_workflow.setdefault(workflow_id, set()).add(row["id"])
        if workflow_id not in newest or rank > newest[workflow_id][0]:
            newest[workflow_id] = (rank, row)
    return {run_id: newest[workflow_id][1] for workflow_id, ids in ids_by_workflow.items()
            for run_id in ids if run_id != newest[workflow_id][1]["id"]}


_EXPRESSION = re.compile(r"\$\{\{.+?\}\}")


def _template_covered(check: dict, jobs: list) -> bool:
    """Only a never-run template can stand for a set of successful expansions."""
    if check.get("status") != "completed" or check.get("conclusion") not in ("cancelled", "skipped"):
        return False
    parts = _EXPRESSION.split(check["name"])
    # Commit to the earliest interior separators: later ones only leave less
    # room for the suffix. Avoid combinatorial backtracking on many expressions.
    pattern = re.escape(parts[0]) + "".join(f"(?>.+?{re.escape(p)})" for p in parts[1:-1])
    pattern += ".+?" + re.escape(parts[-1])
    matches = [c for c in jobs if re.fullmatch(pattern, c["name"])]
    return bool(matches) and all(c.get("conclusion") == "success" for c in matches)


def _job_covered(check: dict, jobs: list, names: set[str], complete: bool) -> bool:
    # A literal template twin must not bypass the all-matches success rule.
    if check.get("conclusion") != "success" and _EXPRESSION.search(check["name"]):
        return complete and _template_covered(check, jobs)
    return check["name"] in names


def _superseded_checks(older: list, newest: dict, jobs: list) -> tuple[set[int], bool]:
    """Return replaced check ids and whether every older job name has an answer.

    Both lists contain only mapped Actions jobs at the exact head. A pass needs
    its name reported again. A non-pass also needs full coverage of the older
    run and a success for this job (all matches for a template).
    """
    names = {c["name"] for c in jobs}
    complete = newest.get("status") == "completed" and all(c.get("status") == "completed" for c in jobs)
    covered = all(_job_covered(c, jobs, names, complete) for c in older)
    if not complete:
        return set(), covered
    passed = {c["name"] for c in jobs if c.get("conclusion") == "success"}
    replaced = set()
    for check in older:
        if check.get("status") != "completed":
            continue
        same_name_pass = check.get("conclusion") == "success" and check["name"] in names
        # Only a proven expansion can be covered without a literal name.
        if same_name_pass or (covered and (check["name"] in passed or check["name"] not in names)):
            replaced.add(check["id"])
    return replaced, covered


def _workflow_outcomes(superseding: dict, by_run: dict, sha: str, receipt: dict) -> tuple[set[int], list[str]]:
    """Compute coverage once per older run and record each workflow blocker once."""
    replaced = set()
    blockers = {}
    for older_id, older in by_run.items():
        newest = superseding.get(older_id)
        if newest is None or newest.get("status") != "completed":
            continue
        run_id = newest["id"]
        jobs = by_run.get(run_id, [])
        ids, covered = _superseded_checks(older, newest, jobs)
        replaced.update(ids)
        result = newest.get("conclusion")
        if covered or run_id in blockers:
            continue
        # A nominal success with zero jobs cannot prove a pass. Preserve the
        # missing verdict without falsely marking the older pass superseded.
        if result == "success" and (jobs or not any(c.get("conclusion") == "success" for c in older)):
            continue
        blockers[run_id] = "missing" if result == "success" else _classify(newest, sha, result, True)
        receipt["checks"].append({"name": newest.get("name"), "id": run_id, "run_id": run_id,
                                  "url": newest.get("html_url"), "head_sha": sha,
                                  "classification": blockers[run_id], "conclusion": result})
    return replaced, list(blockers.values())


def _current_checks(repo: str, sha: str, profile_home: str | None, runs: list, receipt: dict) -> tuple[list, list[str]]:
    """Return current checks and workflow-level blockers at this head.

    Runs BEFORE grouping because ``filter=latest`` is per check suite: a re-trigger that
    makes a second suite delivers two copies of each job name, and the grouping rules
    below (a failure blocks whatever the order) cannot tell which run is newer. Each drop
    is proven by :func:`_superseded_checks`; every dropped check stays in the receipt as
    ``superseded_run``. Anything unproven is kept (fail closed).
    """
    job_url = re.compile(rf"https://github\.com/{re.escape(repo)}/actions/runs/(\d+)/job/\d+", re.IGNORECASE)
    mapped = {}
    by_run: dict[int, list] = {}
    for check in runs:
        # Third-party apps control their own details URLs; only trust GitHub Actions.
        if check.get("head_sha") == sha and (check.get("app") or {}).get("id") == _GITHUB_ACTIONS_APP_ID:
            match = job_url.fullmatch(check.get("details_url") or "")
            if match:
                mapped[check["id"]] = int(match[1])
                by_run.setdefault(int(match[1]), []).append(check)
    if not mapped:
        return runs, []
    try:
        superseding = _superseding_runs(repo, sha, profile_home)
    except (_GateAuthError, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, IndexError):
        # Optional evidence: without a complete listing every check still counts.
        return runs, []
    replaced, blockers = _workflow_outcomes(superseding, by_run, sha, receipt)
    current = []
    waiting: set[tuple[int, str]] = set()
    for check in runs:
        run_id = mapped.get(check["id"])
        newest = superseding.get(run_id) if run_id is not None else None
        if newest is not None and newest.get("status") != "completed" and (newest["id"], check["name"]) not in waiting:
            # A newer run of this workflow exists but is queued/waiting/in progress (for example held
            # by a concurrency group) and may report no jobs yet. Its answer for this job is still
            # owed, so an older result must not decide the head: add one blocking pending check.
            waiting.add((newest["id"], check["name"]))
            current.append({"id": newest["id"], "name": check["name"], "status": newest.get("status") or "pending",
                            "conclusion": None, "head_sha": sha, "html_url": newest.get("html_url"),
                            "app": check.get("app"), "run_id": newest["id"]})
        if newest is None or check["id"] not in replaced:
            current.append(check)
            continue
        # Audit only: these entries must not make an otherwise empty check set pass.
        receipt["checks"].append({"name": check["name"], "id": check["id"], "run_id": run_id,
                                  "superseded_by_run_id": newest["id"],
                                  "url": check["details_url"], "head_sha": sha,
                                  "classification": "superseded_run", "conclusion": check.get("conclusion")})
    return current, blockers


# Among remaining checks, skipped/neutral twins never undo a same-name pass.
# Only conclusions that mean "did not run" belong here: cancelled, timed_out,
# action_required and failure mean a run started and did not pass, so a pass in
# another suite never excuses them (a concurrency cancel-in-progress twin included).
_DUPLICATE_SAFE = frozenset({"skipped", "neutral"})
# A lone ``skipped`` check (no passing same-name twin) is a job a workflow ``if:`` or
# path filter turned off, e.g. ``build`` on a docs-only PR. GitHub counts a skipped
# required check as passing, so it passes here too (classification ``skipped``) unless
# its own check suite holds a sibling run that did not finish cleanly: a job skipped
# because a ``needs:`` job failed or was cancelled sits beside that failure, so the
# skip was for a bad reason and keeps blocking. Fail closed without a suite id.
# ``neutral`` gets no such pass; it only has the same-name upgrade above.
_CLEAN_SIBLING = frozenset({"success", "skipped", "neutral"})
# Per-check classifications that let the card complete; anything else blocks.
_PASSING = frozenset({"success", "superseded", "superseded_run", "skipped"})


def _suite_index(runs: list) -> dict:
    """check_suite id -> [(run id, state)] for every head run; state is the conclusion,
    or ``pending`` while the run has not completed."""
    suites: dict = {}
    for run in runs:
        suite_id = (run.get("check_suite") or {}).get("id")
        if suite_id is not None:
            state = run.get("conclusion") if run.get("status") == "completed" else "pending"
            suites.setdefault(suite_id, []).append((run["id"], state))
    return suites


def _skipped_by_filter(check: dict, suites: dict) -> bool:
    """True for a skipped check run whose check suite has no unclean sibling."""
    suite_id = (check.get("check_suite") or {}).get("id")
    if suite_id is None:
        return False
    return all(state in _CLEAN_SIBLING for rid, state in suites.get(suite_id, ()) if rid != check["id"])


def _record_group(receipt: dict, name: str, checks: list[dict], sha: str, suites: dict) -> list[str]:
    """Record every check reported under ``name`` and return their classifications.

    ``checks`` are check runs (they carry ``conclusion``) or legacy statuses (``state``);
    ``suites`` is :func:`_suite_index` of all runs at ``sha``. Two upgrades exist, both
    only from ``infra`` and only for a completed ``skipped``/``neutral`` check:
    ``superseded`` when another check of the same name passed at ``sha``, and (``skipped``
    runs only) ``skipped`` when a workflow filter turned it off, i.e. its check suite has
    no sibling that is anything but success/skipped/neutral (failure, cancelled, timed_out,
    action_required, stale or still running). GitHub treats a skipped required check as
    passing; a bad sibling means it was skipped for a bad reason. Every other
    classification stands as is, whatever the run order: a failure, cancelled, timed_out
    or action_required check blocks even when another same-name check passed. The one
    exception is decided BEFORE grouping by :func:`_current_checks`: an older workflow
    run's check that a newer completed run of the same workflow answered with a
    same-name success or successful template expansions. Stale and pending checks never upgrade.
    """
    classified: list[tuple[dict, str | None, str]] = []
    for check in checks:
        is_run = "conclusion" in check
        outcome = check.get("conclusion") if is_run else check["state"]
        classified.append((check, outcome, _classify(check, sha, outcome, is_run)))
    passed = any(c == "success" for _, _, c in classified)
    result = []
    for check, outcome, classification in classified:
        if classification == "infra" and outcome in _DUPLICATE_SAFE:
            if passed:
                classification = "superseded"
            elif outcome == "skipped" and "conclusion" in check and _skipped_by_filter(check, suites):
                classification = "skipped"
        receipt["checks"].append({"name": name, "id": check["id"],
            "url": check.get("html_url") or check.get("target_url"),
            "head_sha": check.get("head_sha", check.get("sha")),
            "classification": classification, "conclusion": outcome})
        result.append(classification)
    return result


def _required_outcomes(required: set, runs: list, statuses: list, sha: str, receipt: dict) -> list:
    outcomes = []
    suites = _suite_index(runs)
    for context, app_id in sorted(required, key=str):
        matching = [r for r in runs if r["name"] == context and
                    (app_id in (None, -1) or r["app"]["id"] == app_id)]
        # A legacy status can satisfy an unpinned context, but never a check pinned to an app.
        legacy = [s for s in statuses if s["context"] == context] if app_id in (None, -1) else []
        selected = matching + ([max(legacy, key=lambda s: s["id"])] if legacy else [])
        if not selected:
            outcomes.append("missing")
            receipt["checks"].append({"name": context, "classification": "missing", "head_sha": sha})
        outcomes += _record_group(receipt, context, selected, sha, suites)
    return outcomes


def _all_head_outcomes(runs: list, statuses: list, sha: str, receipt: dict) -> list:
    """Every latest check run plus the newest legacy status per context, all at ``sha``."""
    latest: dict = {}
    for status in statuses:
        if status["context"] not in latest or status["id"] > latest[status["context"]]["id"]:
            latest[status["context"]] = status
    by_name: dict = {}
    for run in runs:
        by_name.setdefault(run["name"], []).append(run)
    suites = _suite_index(runs)
    outcomes = [x for name, group in by_name.items() for x in _record_group(receipt, name, group, sha, suites)]
    for context, status in sorted(latest.items()):
        outcomes += _record_group(receipt, context, [status], sha, suites)
    return outcomes


def _has_active_workflows(repo: str, sha: str, profile_home: str | None) -> bool:
    """True when an enabled Actions workflow could report at ``sha``: CI may still be
    queued, so zero checks means "not yet", never "nothing to run".

    Relevant = enabled AND its file is in the head commit's ``.github/workflows`` (the
    tree GitHub runs PR/push workflows from), or a GitHub-managed ``dynamic/`` workflow
    (e.g. CodeQL default setup). A workflow enabled only on an unrelated branch never
    runs for this PR and must not hold the card forever.
    """
    pages = _api(f"repos/{repo}/actions/workflows?per_page=100", paginate=True, profile_home=profile_home)
    workflows = [w for page in pages for w in page["workflows"]]
    if len(workflows) != pages[0]["total_count"]:
        raise ValueError("Incomplete workflow pagination")
    active = {w["path"] for w in workflows if w["state"] == "active"}
    if any(path.startswith("dynamic/") for path in active):
        return True
    if not active:
        return False
    try:
        listing = _api(f"repos/{repo}/contents/.github/workflows?ref={sha}", profile_home=profile_home)
    except _GateAuthError as exc:
        if exc.status != 404:  # the repo is readable (GraphQL), so 404 = no workflow dir at sha
            raise
        return False
    return bool(active & {entry["path"] for entry in listing})


def _classify(check: dict, sha: str, outcome: str | None, is_run: bool) -> str:
    if check.get("head_sha", check.get("sha")) != sha:
        return "stale"
    if is_run and check.get("status") != "completed":
        return "pending"
    return {"success": "success", "failure": "failure", "error": "infra", "pending": "pending"}.get(outcome, "infra")
