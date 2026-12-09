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
import tools.action_item_tools  # noqa: F401  (registers the tools)
from tools.registry import invalidate_check_fn_cache, registry

GOOD = {"link": "t_1a2b3c4d", "title": "Your tap is waiting", "body": "Merge window closes in 40 min.",
        "dedupe_key": "t_1a2b3c4d-merge"}


@pytest.fixture
def script(tmp_path, monkeypatch):
    path = tmp_path / "scripts" / "notify_jack.py"
    path.parent.mkdir()
    path.write_text("# stub: never run\n", encoding="utf-8")
    monkeypatch.setattr(notify, "script_path", lambda: path)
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
    assert schema["parameters"]["required"] == ["link", "title", "body", "dedupe_key"]
    assert "sender" not in schema["parameters"]["properties"]


def test_argv_is_exact_and_sender_comes_from_the_session(script, runs):
    out = call()
    assert out == {"sent": 1, "held": False, "refused": None}
    (run,) = runs.calls
    assert run["argv"] == [sys.executable, str(script), "--sender=crew-pilot-captain", "--link=t_1a2b3c4d",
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


def test_a_sender_argument_is_refused_and_nothing_runs(script, runs):
    out = call(sender="main-captain")
    assert "unknown parameter" in out["error"] and "sender" in out["error"]
    assert runs.calls == []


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


def test_a_refusal_is_a_tool_error_with_the_scripts_reason(script, runs):
    runs.state["answer"] = (json.dumps({"sent": 0, "held": False, "retry_at": 99, "retry_in_seconds": 600,
                                        "refused": "rate limit: 3 pushes per hour per sender"}), 2)
    out = call()
    assert "rate limit: 3 pushes per hour per sender" in out["error"] and out["retry_in_seconds"] == 600


@pytest.mark.parametrize("reason", ["no_subscription", "delivery_failed"])
def test_nothing_delivered_is_an_error_too(script, runs, reason):
    runs.state["answer"] = (json.dumps({"sent": 0, "held": False, "refused": reason}), 1)
    assert reason in call()["error"]


def test_a_missing_script_is_a_clear_error(tmp_path, monkeypatch, runs):
    monkeypatch.setattr(notify, "script_path", lambda: tmp_path / "scripts" / "notify_jack.py")
    out = call()
    assert "missing" in out["error"] and "install" in out["error"]
    assert runs.calls == []


def test_non_json_output_and_a_timeout_are_errors(script, runs, monkeypatch):
    runs.state["answer"] = ("Traceback...", 1)
    assert "without a JSON answer" in call()["error"]

    def hang(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(notify.subprocess, "run", hang)
    assert "did not finish" in call()["error"]


def test_script_path_is_under_the_hermes_root_scripts_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    assert notify.script_path().parts[-2:] == ("scripts", "notify_jack.py")
