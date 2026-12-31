"""A Kanban card's test run is capped at 3 workers; everything else is unchanged."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def _workers_after_cap(extra_env: dict[str, str]) -> tuple[str, str]:
    """Run the sourced helper in a clean bash; return (HERMES_TEST_WORKERS, stdout)."""
    env = {"PATH": os.environ["PATH"], **extra_env}
    out = subprocess.run(
        [
            "bash",
            "-c",
            f'. "{SCRIPTS}/_card_test_workers.sh"; hermes_cap_card_test_workers; '
            'echo "WORKERS=${HERMES_TEST_WORKERS-unset}"',
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    workers = re.search(r"^WORKERS=(.*)$", out, re.M).group(1)
    return workers, out


def test_card_without_setting_gets_three_and_says_how_to_override():
    workers, out = _workers_after_cap({"HERMES_KANBAN_TASK": "t_1"})
    assert workers == "3"
    assert "HERMES_TEST_WORKERS" in out and "-j" in out


def test_card_terminal_with_only_workspace_variable_is_capped():
    workers, _ = _workers_after_cap({"HERMES_KANBAN_WORKSPACE": "/w"})
    assert workers == "3"


def test_card_with_explicit_setting_keeps_it():
    workers, out = _workers_after_cap({"HERMES_KANBAN_TASK": "t_1", "HERMES_TEST_WORKERS": "7"})
    assert workers == "7"
    assert "limited" not in out


def test_no_card_keeps_the_runner_default():
    workers, out = _workers_after_cap({})
    assert workers == "unset"
    assert "limited" not in out


def test_dash_j_beats_the_variable(tmp_path):
    (tmp_path / "test_one.py").write_text("def test_ok():\n    assert True\n")
    out = subprocess.run(
        [sys.executable, str(SCRIPTS / "run_tests_parallel.py"), "-j", "2", "--paths", str(tmp_path)],
        env={**os.environ, "HERMES_TEST_WORKERS": "3"},
        capture_output=True,
        text=True,
    ).stdout
    assert "(2 workers)" in out
