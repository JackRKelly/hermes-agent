"""One ego invocation per evaluation. Only the private FIFO ever carries JS from the vault."""

import errno
import json
import os
import secrets
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from agent.memory_provider import spawn_context_thread
from hermes_constants import get_scratch_dir
from hermes_platform.resolver import LookupContext, locate_command
from hermes_platform.resolver.known_dirs import user_local_bin
from tools.environments.local import served_profile_child_env

_TIMEOUT = 60
_WRITE_TIMEOUT = 30


def _feed(pipe: Path, data: bytes, stop: threading.Event, sent: threading.Event) -> None:
    # A refusal may never open the reader; a stalled reader may also leave a full pipe.
    deadline = time.monotonic() + _WRITE_TIMEOUT
    fd = None
    pending = memoryview(data)
    try:
        while not stop.is_set() and time.monotonic() < deadline:
            try:
                if fd is None:
                    fd = os.open(pipe, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
                pending = pending[os.write(fd, pending):]
                if not pending:
                    sent.set()
                    return
            except OSError as exc:
                if exc.errno not in (errno.ENXIO, errno.EAGAIN):
                    return
                stop.wait(0.01)
    finally:
        if fd is not None:
            os.close(fd)


def _script(space: str, label: str, pipe: Path, marker: str, secret: bool) -> bytes:
    # task.page returns a handle even for a nonexistent label. Verify membership before reading.
    return f'''try {{
  const task = await useTaskSpace({json.dumps(space)});
  const label = {json.dumps(label)};
  if (task.ownership === 'agent' && (await task.tabs()).some(t => t.label === label)) {{
    const page = task.page(label);
    const fs = await import('node:fs/promises');
    const expr = await fs.readFile({json.dumps(str(pipe))}, 'utf8');
    let value = await page.evaluate(expr);
    if ({json.dumps(secret)}) {{
      // Never echo the page's raw reply on a write, even in a successful round.
      const r = JSON.parse(value);
      value = r.refused === 'origin_changed' ? {{refused:'origin_changed'}} : {{filled: Number(r.filled > 0)}};
    }}
    console.log('{marker}' + JSON.stringify(value));
  }}
}} catch {{ /* Silence exceptions that may contain the evaluated source. */ }}'''.encode()


def evaluate(space: str, label: str, expression: str, *, secret: bool):
    """Deliver a script or raise a fixed error without chaining child output into the exception."""
    try:
        return _invoke(space, label, expression, secret)
    except Exception:  # health: allow BLE001 -- discard even decoding and timeout errors containing output
        refusal = RuntimeError("Ego page unavailable")
    # Raise outside the handler: even __context__ must not retain child output.
    raise refusal


def _invoke(space: str, label: str, expression: str, secret: bool):
    # Pin the user-installed CLI: a task's PATH must not select the reader of a credential.
    ego = locate_command("ego-browser", LookupContext(path=""), known_dirs=user_local_bin())
    if not ego.found:
        raise FileNotFoundError("Ego unavailable")
    env = served_profile_child_env(inherit_credentials=False)
    # Exclude even passthrough credentials and interpreter startup hooks.
    env = {k: env[k] for k in ("HOME", "PATH", "TMPDIR") if k in env}
    marker = f"EGOV{secrets.token_hex(16)}:"
    with tempfile.TemporaryDirectory(prefix="ego-vault-", dir=get_scratch_dir()) as directory:
        pipe = Path(directory) / "script"
        os.mkfifo(pipe, 0o600)
        script = _script(space, label, pipe, marker, secret)
        stop, sent = threading.Event(), threading.Event()
        writer = spawn_context_thread(_feed, name="ego-vault", args=(pipe, expression.encode(), stop, sent))
        writer.start()
        try:
            # Own session: a timeout must kill anything the CLI forked, not only its direct pid.
            child = subprocess.Popen([*ego.command, "nodejs"], env=env, start_new_session=True,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            try:
                stdout, _ = child.communicate(script, timeout=_TIMEOUT)
            except BaseException:
                # Killed before reaping, so the group id cannot have been recycled yet.
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    # macOS can deny the signal when only a zombie remains to be reaped.
                    pass
                child.kill()
                child.wait()
                raise
        finally:
            stop.set()
            writer.join()
        if child.returncode or not sent.is_set():
            raise RuntimeError("Ego evaluation refused")
        line = next(line for line in stdout.splitlines() if line.startswith(marker.encode()))
        return json.loads(line[len(marker):])
