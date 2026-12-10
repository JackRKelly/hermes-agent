"""The bash wrapper reports each pipeline segment's own exit status."""

import os
import subprocess

import pytest

from pm import shell as pm_shell
from tools.environments.base_session_env import _split_cwd_marker, _wrap_command_script

CWD_MARKER = "__HERMES_CWD_test__"
PIPE_MARKER = "__HERMES_PIPE_test__"


def _bash_binaries() -> list[str]:
    """The bash the terminal tool picks plus both macOS bashes, one per real binary.

    macOS ships bash 3.2 at ``/bin/bash`` and Homebrew bash 5 elsewhere; which one the tool
    gets depends on PATH, so the wrapper has to behave the same on each.
    """
    seen: dict[str, str] = {}
    for candidate in (pm_shell.bash(), "/bin/bash", "/opt/homebrew/bin/bash"):
        if candidate and os.path.isfile(candidate):
            seen.setdefault(os.path.realpath(candidate), candidate)
    return list(seen.values())


@pytest.fixture(params=_bash_binaries())
def bash(request) -> str:
    return request.param


def _script(command: str, pipe_marker: str = PIPE_MARKER) -> str:
    return _wrap_command_script(
        command, quoted_cwd="/tmp", quoted_snap="/nonexistent-snapshot",
        snap_tmp_template="/tmp/hermes-snap.XXXXXX", passthrough_names=(),
        snapshot_ready=False, cwd_marker=CWD_MARKER, pipe_marker=pipe_marker,
    )


def _run_result(bash: str, command: str, pipe_marker: str = PIPE_MARKER) -> subprocess.CompletedProcess:
    return subprocess.run(
        [bash, "-c", _script(command, pipe_marker)], capture_output=True, text=True, check=False,
    )


def _run(bash: str, command: str) -> str:
    return _run_result(bash, command).stdout


def test_pipeline_status_captures_the_leading_command(bash):
    output = _run(bash, "false | true")

    assert f"{PIPE_MARKER}1 0{PIPE_MARKER}" in output


def test_plain_command_reports_one_status(bash):
    output = _run(bash, "false")

    assert f"{PIPE_MARKER}1{PIPE_MARKER}" in output


def _seen(result: subprocess.CompletedProcess) -> tuple[int, str, str]:
    """Exit code and output as the model sees them, markers stripped like production does."""
    stdout = result.stdout
    for marker in (PIPE_MARKER, CWD_MARKER):
        split = _split_cwd_marker(stdout, marker)
        stdout = split[1] if split else stdout
    return result.returncode, stdout, result.stderr


@pytest.mark.parametrize(
    ("command", "exit_code", "stdout"),
    [
        ("if false; then echo yes; fi", 0, ""),
        ("while read line; do echo \"$line\"; done < /dev/null", 0, ""),
        ("set -o pipefail; false | true", 1, ""),
        ("! false", 0, ""),
        ("! true", 1, ""),
        ("echo 'unbalanced", 2, ""),
        ('echo "unbalanced', 2, ""),
        ("echo $(echo unclosed", 2, ""),
        ("echo hi \\", 0, None),
        ("cat <<'EOF'\nunterminated heredoc", 0, "unterminated heredoc\n"),
        ("exit 3", 3, ""),
        ("trap 'echo T' ERR; false", 1, "T\n"),
    ],
)
def test_capturing_pipestatus_changes_nothing_the_model_sees(bash, command, exit_code, stdout):
    """The capture is side data: the shell's own ``$?`` and output, no wrapper text."""
    seen_code, seen_stdout, seen_stderr = _seen(_run_result(bash, command))
    bare = subprocess.run([bash, "-c", command], capture_output=True, text=True, check=False)

    # ``stdout=None`` marks output that differs per bash version (``echo hi \``): the bare run is the truth.
    assert (seen_code, seen_stdout) == (exit_code, bare.stdout if stdout is None else stdout)
    assert (seen_code, seen_stdout) == (bare.returncode, bare.stdout)
    assert "__hermes" not in seen_stderr
