"""``notify_jack`` through the real registry: argument checks, session-derived sender, exact argv, refusals.

The installed assistant script is never run: ``subprocess.run`` is replaced, so no push can go out.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

import tools.action_item_notify as notify
import tools.action_item_tools  # registers the tools
from tools.registry import invalidate_check_fn_cache, registry

# The fixtures below replace ``sender_python`` with a stub; the interpreter-selection tests need the real one.
REAL_SENDER_PYTHON = notify.sender_python

GOOD = {"link": "t_1a2b3c4d", "title": "Your tap is waiting", "body": "Merge window closes in 40 min.",
        "dedupe_key": "t_1a2b3c4d-merge"}


@pytest.fixture(autouse=True)
def push_log(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    return tmp_path / "action-items" / "push-log.jsonl"


def assert_failure(out, push_log, step):
    assert out["error"].startswith("notify_jack:")
    line, = push_log.read_text().splitlines()
    row = json.loads(line)
    assert row["event"] == "refused" and row["rule"] == "agent"
    assert row["sender"] == "crew-pilot-captain" and row["item"] == GOOD["link"]
    assert row["tag"] == f"agent:crew-pilot-captain:{GOOD['dedupe_key']}"
    assert row["at"] and row["time"] and 0 < len(row["reason"]) <= 200
    for private in (GOOD["title"], GOOD["body"], "private-token", "https://push.example", "malformed install record"):
        assert private not in line
    assert out["error"].endswith(step)


@pytest.fixture
def script(tmp_path, monkeypatch):
    path = tmp_path / "scripts" / "notify_jack.py"
    path.parent.mkdir()
    path.write_text("# stub: never run\n", encoding="utf-8")
    monkeypatch.setattr(notify, "script_path", lambda: path)
    # A stand-in interpreter file: the tool checks it exists, and subprocess.run is faked, so it never runs.
    python = tmp_path / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("# stub: never run\n", encoding="utf-8")
    monkeypatch.setattr(notify, "sender_python", lambda: python)
    monkeypatch.setenv("HERMES_PROFILE", "crew-pilot-captain")
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID"):
        monkeypatch.delenv(var, raising=False)
    invalidate_check_fn_cache()
    return path


@pytest.fixture
def runs(monkeypatch):
    """Capture subprocess calls; ``answer`` is the (stdout, returncode) the fake script gives."""
    calls: list[dict] = []
    state = {"answer": (json.dumps({"sent": 1, "held": False, "refused": None}), 0)}

    def fake_run(argv, **kwargs):
        calls.append({"argv": argv, **kwargs})
        out, code = state["answer"]
        return subprocess.CompletedProcess(argv, code, stdout=out, stderr="")

    monkeypatch.setattr(notify.subprocess, "run", fake_run)
    return type("Runs", (), {"calls": calls, "state": state})


def call(**overrides) -> dict:
    args = {**GOOD, **overrides}
    args = {k: v for k, v in args.items() if v is not ...}
    return json.loads(registry.dispatch("notify_jack", args))


def test_registered_in_action_item_toolset_for_every_profile(script):
    assert registry.get_toolset_for_tool("notify_jack") == "action_item"
    schema = registry.get_schema("notify_jack")
    assert schema is not None
    assert schema["parameters"]["required"] == ["link", "title", "body", "dedupe_key"]
    assert "sender" not in schema["parameters"]["properties"]
    description = schema["description"].lower()
    assert "rate limit" not in description and "rate-limit" not in description
    assert "sender and dedupe_key for six hours" in description
    assert "urgent is only for a release or a deadline within 2 hours" in description
    assert "action item or card that waits for him, never for routine status" in description
    assert "question mark is refused" in description and "pushes go out at any hour" in description


def test_argv_is_exact_and_sender_comes_from_the_session(script, runs):
    out = call()
    assert out == {"sent": 1, "held": False, "refused": None}
    (run,) = runs.calls
    python = str(script.parent.parent / "venv" / "bin" / "python")
    assert run["argv"] == [python, str(script), "--sender=crew-pilot-captain", "--link=t_1a2b3c4d",
                           "--title=Your tap is waiting", "--body=Merge window closes in 40 min.",
                           "--dedupe-key=t_1a2b3c4d-merge", "--json"]
    assert run.get("shell") is not True and run["timeout"] == notify.RUN_TIMEOUT


def test_the_script_runs_with_a_sanitized_env(script, runs, monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake-provider-secret")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-bot-token")
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path / "kanban"))
    call()
    (run,) = runs.calls
    env = run["env"]
    assert "OPENAI_API_KEY" not in env and "TELEGRAM_BOT_TOKEN" not in env
    assert env["HERMES_KANBAN_HOME"] == str(tmp_path / "kanban")
    assert env.get("HOME") == os.environ.get("HOME")


def test_urgent_adds_the_flag_and_an_action_item_id_is_accepted(script, runs):
    call(urgent=True, link="crew:t_1a2b3c4d@4521")
    argv = runs.calls[0]["argv"]
    assert "--urgent" in argv and "--link=crew:t_1a2b3c4d@4521" in argv and argv[-1] == "--json"


def test_a_sender_argument_is_refused_and_nothing_runs(script, runs, push_log):
    out = call(sender="main-captain", **{"private-token": True})
    assert "unknown parameter" in out["error"] and "sender" in out["error"]
    assert_failure(out, push_log, "Remove the unknown parameters and retry.")
    assert runs.calls == []


def test_invalid_shape_logs_once(script, runs, push_log):
    assert_failure(call(urgent=1), push_log, "Fix the argument shown and retry.")


@pytest.mark.parametrize("key", ["https://push.example/private-token", "private-token"])
def test_invalid_identifiers_are_not_logged(script, runs, push_log, key):
    assert "error" in call(link="private-token", dedupe_key=key, urgent=1)
    line, = push_log.read_text().splitlines()
    assert "private-token" not in line and "push.example" not in line


def test_log_write_failure_preserves_error(script, runs, push_log):
    push_log.mkdir(parents=True)
    assert call(urgent=1)["error"] == "notify_jack: urgent must be true or false. Fix the argument shown and retry."


def test_a_title_starting_with_a_dash_stays_a_value(script, runs):
    call(title="-3 days left")
    assert "--title=-3 days left" in runs.calls[0]["argv"]


@pytest.mark.parametrize("overrides", [
    {"link": ""}, {"link": "--help"}, {"link": "a b"}, {"link": ...},
    {"title": ""}, {"title": "x" * 61}, {"body": ""}, {"body": "y" * 141},
    {"dedupe_key": ""}, {"dedupe_key": ...}, {"dedupe_key": "bad key"}, {"urgent": "yes"}, {"urgent": 1},
])
def test_invalid_arguments_are_errors_and_nothing_runs(script, runs, overrides):
    assert "error" in call(**overrides)
    assert runs.calls == []


def test_limits_are_inclusive(script, runs):
    assert "error" not in call(title="t" * 60, body="b" * 140)


def test_held_is_passed_through_as_success(script, runs):
    runs.state["answer"] = (json.dumps({"sent": 0, "held": True, "refused": None}), 0)
    assert call() == {"sent": 0, "held": True, "refused": None}


def test_a_refusal_is_a_tool_error_with_the_scripts_reason(script, runs, push_log):
    reason = "already sent for dedupe key 'merge'; wait until the six-hour window ends before reminding"
    runs.state["answer"] = (json.dumps({"sent": 0, "held": False, "retry_at": 99, "retry_in_seconds": 600,
                                        "refused": reason}), 2)
    out = call()
    assert reason in out["error"] and out["retry_in_seconds"] == 600 and out["retry_at"] == 99
    assert not push_log.exists()  # the script already logged this refusal


@pytest.mark.parametrize("reason", ["no_subscription", "delivery_failed"])
def test_nothing_delivered_is_an_error_too(script, runs, reason):
    runs.state["answer"] = (json.dumps({"sent": 0, "held": False, "refused": reason}), 1)
    assert reason in call()["error"]


def test_a_missing_script_is_a_clear_error(script, runs, push_log):
    script.unlink()
    out = call()
    assert "missing" in out["error"] and "install" in out["error"]
    assert_failure(out, push_log, "Run the assistant install and retry.")
    assert runs.calls == []


def test_non_json_output(script, runs, push_log):
    runs.state["answer"] = ("Traceback... https://push.example/private-token", 1)
    out = call()
    assert "without a JSON answer" in out["error"] and "private-token" not in out["error"]
    assert_failure(out, push_log, "Check push-log.jsonl before retrying with the same key.")


def test_timeout(script, monkeypatch, push_log):
    def hang(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(notify.subprocess, "run", hang)
    out = call()
    assert "did not finish" in out["error"]
    assert_failure(out, push_log, "Check push-log.jsonl before retrying with the same key.")


def test_os_error(script, monkeypatch, push_log):
    def fail(argv, **kwargs):
        raise OSError("private-token")

    monkeypatch.setattr(notify.subprocess, "run", fail)
    assert_failure(call(), push_log, "Retry once with the same key.")


def test_script_path_is_under_the_hermes_root_scripts_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    assert notify.script_path().parts[-2:] == ("scripts", "notify_jack.py")


@pytest.fixture
def real_selection(script, monkeypatch):
    """Use the real ``sender_python`` with PM's two lookups patched: ``(store python or None, env python)``."""
    monkeypatch.setattr(notify, "sender_python", REAL_SENDER_PYTHON)

    def select(store, project):
        monkeypatch.setattr("hermes_cli._launchers.resolve_store_python", lambda repo: store)
        if isinstance(project, Exception):
            def boom(repo):
                raise project
            monkeypatch.setattr("pm.environments.project_python", boom)
        else:
            monkeypatch.setattr("pm.environments.project_python", lambda repo: project)

    return select


def test_a_pm_install_runs_the_sender_on_the_dependency_env_python_not_the_store_python(
        real_selection, runs, tmp_path):
    env_python = tmp_path / "env" / "bin" / "python"
    env_python.parent.mkdir(parents=True)
    env_python.write_text("# stub\n", encoding="utf-8")
    real_selection(tmp_path / "store" / "bin" / "python3", env_python)
    assert "error" not in call()
    argv0 = runs.calls[0]["argv"][0]
    assert argv0 == str(env_python) and argv0 != sys.executable


def test_a_non_pm_install_keeps_the_running_interpreter(real_selection, runs):
    real_selection(None, RuntimeError("project_python must not be asked without a store python"))
    assert "error" not in call()
    assert runs.calls[0]["argv"][0] == sys.executable


def test_c_a_missing_env_interpreter_is_an_error_and_nothing_runs(real_selection, runs, tmp_path, push_log):
    missing = tmp_path / "gone" / "bin" / "python"
    real_selection(tmp_path / "store" / "bin" / "python3", missing)
    out = call()
    assert f"dependency environment interpreter is missing: {missing}" in out["error"]
    assert_failure(out, push_log, "Repair the Hermes dependency environment and retry.")
    assert "Nothing was sent" in out["error"] and runs.calls == []


def test_c_a_malformed_pm_record_is_an_error_and_nothing_runs(real_selection, runs, tmp_path, push_log):
    real_selection(tmp_path / "store" / "bin" / "python3", RuntimeError("malformed install record"))
    out = call()
    assert "malformed install record" in out["error"] and "Nothing was sent" in out["error"]
    assert_failure(out, push_log, "Repair the Hermes dependency environment and retry.")
    assert runs.calls == []


def _selected_venv(tmp_path, *, with_cryptography: bool):
    """A venv shaped like PM's selected one: its own ``bin/python`` and site-packages, no system packages."""
    from pathlib import Path

    from pm.environments import site_packages

    venv = tmp_path / "selected-venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").symlink_to(sys.executable)
    (venv / "pyvenv.cfg").write_text(
        f"home = {Path(sys.base_prefix) / 'bin'}\ninclude-system-site-packages = false\n", encoding="utf-8")
    deps = site_packages(venv)
    deps.mkdir(parents=True)
    if with_cryptography:
        (deps / "cryptography.py").write_text("__version__ = 'stub'\n", encoding="utf-8")
    return venv


@pytest.mark.parametrize(("with_cryptography", "expect_ok"), [(True, True), (False, False)])
def test_d_the_selected_env_python_is_chosen_and_must_hold_cryptography(
        tmp_path, monkeypatch, with_cryptography, expect_ok):
    """Drives PM's real ``project_python`` (only the store lookup and ``selected_venv`` are patched, as in
    the cron script test): the chosen interpreter is the selected venv's, and an isolated (``-I``) child of
    it imports ``cryptography`` only when that venv carries it. The twin without it is the red case: a
    sender python lacking ``cryptography`` (the bare store python) exits non-zero."""
    venv = _selected_venv(tmp_path, with_cryptography=with_cryptography)
    monkeypatch.setattr("hermes_cli._launchers.resolve_store_python",
                        lambda repo: tmp_path / "store" / "bin" / "python3")
    monkeypatch.setattr("pm.environments.selected_venv", lambda repo: venv)
    monkeypatch.delenv("PYTHONPATH", raising=False)

    chosen = REAL_SENDER_PYTHON()
    assert chosen == venv / "bin" / "python" and str(chosen) != sys.executable
    done = subprocess.run([str(chosen), "-I", "-c", "import cryptography"],
                          capture_output=True, text=True, timeout=60, check=False)
    assert (done.returncode == 0) is expect_ok, done.stderr
