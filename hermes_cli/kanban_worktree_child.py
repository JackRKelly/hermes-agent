"""Run the entire APFS clone or seed outside the busy gateway's Python lock.

Only the parent loads process supervision and prepares the Git environment. The
child runs with no site packages and reports log records and a boolean on stdout.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

if __name__ == "__main__":
    # -I excludes both the checkout and the caller's potentially untrusted cwd.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hermes_cli import kanban_worktree_clone as clone


class _Relay(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        print(json.dumps([record.levelno, record.getMessage()]), flush=True)


def _main() -> None:
    clone.logger.setLevel(logging.INFO)
    clone.logger.addHandler(_Relay())
    root, target, start, branch, exists = sys.argv[1:]
    env = dict(os.environ)
    if branch:
        copied = clone.clone_from_reference(Path(root), Path(target), branch, exists == "1", start, env)
    else:
        clone.seed_reference(Path(root), Path(target), start, env)
        copied = False
    print(json.dumps(copied))


def _invoke(args: list[str], env: dict) -> bool:
    from hermes_cli.process_identity import spawn_owned, stop_owned_group_survivors

    proc = spawn_owned([sys.executable, "-I", "-S", __file__, *args], purpose="worktree copy",
                       env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        out, err = proc.communicate(timeout=clone.CLONE_DEADLINE_SECONDS + clone.CLEANUP_SECONDS)
    finally:
        # A crashed or timed-out leader can leave Git writing in staging.
        stop_owned_group_survivors(proc.pid, proc=proc)
        proc.wait(timeout=5)
        proc.stdout.close()
        proc.stderr.close()
    result = None
    for line in out.splitlines():
        item = json.loads(line)
        if isinstance(item, bool):
            result = item
        else:
            level, message = item
            clone.logger.log(level, "%s", message)
    if proc.returncode or result is None:
        raise clone.CloneFailed(f"child exited {proc.returncode}: {err[-300:].decode('utf-8', 'replace')}")
    return result


def run_copy(root: Path, target: Path, start: str, env: dict, branch: str = "",
             branch_exists: bool = False) -> bool | None:
    """Clone for *branch*, or seed when omitted. None means an interrupted operation."""
    if clone._clonefile() is None:
        return False
    try:
        return _invoke([str(root), str(target), start, branch, str(int(branch_exists))], env)
    except Exception as exc:  # health: allow BLE001 -- child failure must never prevent a normal add
        if branch:
            clone.logger.warning("worktree clone failed for %s, using a normal checkout: %s", target.name, exc)
        else:
            clone.logger.warning("worktree reference not seeded: %s", exc)
        try:
            git, refdir = clone._prepare(root, env, clone.CLEANUP_SECONDS)
            clone._reap_dead_staging(root, refdir, git)
        except (clone.CloneFailed, OSError, ValueError, subprocess.SubprocessError) as cleanup:
            clone.logger.warning("worktree staging cleanup failed for %s: %s", target.name, cleanup)
        return None


if __name__ == "__main__":
    _main()
