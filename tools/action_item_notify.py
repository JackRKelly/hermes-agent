"""``notify_jack``: push Jack's phone about an Action Item or card that is already waiting.

The tool is a thin pass-through to the installed assistant script ``<hermes root>/scripts/notify_jack.py``.
Every guardrail (the link must resolve, no question marks, dedupe, per-sender rate limit, urgent
only for releases or deadlines within 2 h, the push log) lives in that script, so a rule changes in one place
and no agent can skip it by calling a different path. This module only validates argument shapes, takes the
sender from the session, runs the script with an argv list (no shell) and reports its answer.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from tools.registry import tool_error

TITLE_MAX = 60
BODY_MAX = 140
# Seconds the script may take: it reads the boards and posts to the push services, never waits on a person.
RUN_TIMEOUT = 60
# An Action Item id ``<board>:<card>@<event>`` or a card id ``t_xxxxxxxx``: one token, no whitespace.
_LINK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,199}$")
_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,119}$")

NOTIFY_JACK_SCHEMA = {
    "name": "notify_jack",
    "description": (
        "Push Jack's phone (the Action Items app) about something already waiting. "
        "Use it for an Action Item or card that waits for him, never for routine status, e.g. \"your tap is waiting and the window closes in 40 min\". "
        "It never asks a question: a decision goes in action_item_add, and a title or body with a question mark is refused. "
        "Rate limited per sender, deduplicated by dedupe_key; pushes go out at any hour (Jack uses Do Not Disturb). "
        "urgent is only for a release or a deadline within 2 hours. A refusal comes back as an error with the reason."),
    "parameters": {
        "type": "object",
        "properties": {
            "link": {"type": "string", "description": (
                "Required. The Action Item id <board>:<card>@<event> or the card id t_xxxxxxxx the push is about.")},
            "title": {"type": "string", "description": f"<={TITLE_MAX} chars, plain words, no question."},
            "body": {"type": "string", "description": f"<={BODY_MAX} chars, plain words, no question."},
            "dedupe_key": {"type": "string", "description": (
                "Required. Stable key for this reason (e.g. the card id plus what is waiting): the same key "
                "from the same sender notifies at most once per window.")},
            "urgent": {"type": "boolean", "description": (
                "Default false. High urgency delivery: only for a release or a deadline within 2 hours.")},
        },
        "required": ["link", "title", "body", "dedupe_key"],
    },
}


def script_path() -> Path:
    """The installed script. Resolved at call time from the Hermes root (the profile-independent install
    root that holds ``scripts/``), never an import-time constant."""
    from hermes_constants import get_default_hermes_root

    return get_default_hermes_root() / "scripts" / "notify_jack.py"


def sender_python() -> Path:
    """The interpreter the sender runs on: the selected dependency environment's python on a PM install.

    PM's bare store python has the repo and the dependency site-packages only on its in-process
    ``sys.path``, so a child on it cannot import ``cryptography`` (Web Push signing), the same failure cron's
    no-agent scripts hit (``cron/scheduler_script.py::_posix_cron_script_argv``). A dev venv or other
    non-PM install has no store python and already runs on its own, so ``sys.executable`` is right there.
    May raise ``RuntimeError`` when PM's install record is malformed."""
    from hermes_cli._launchers import resolve_store_python
    from pm.environments import project_python

    repo = Path(__file__).resolve().parents[1]
    if resolve_store_python(repo) is None:
        return Path(sys.executable)
    return project_python(repo)


def _validated(args: dict) -> tuple[dict[str, Any], str | None]:
    """``(clean args, error)``: shapes only; whether the link resolves or the text is allowed is the script's call."""
    for name in ("link", "title", "body", "dedupe_key"):
        if not isinstance(args.get(name), str) or not args[name].strip():
            return {}, f"notify_jack: {name} is required and must be a non-empty string"
    urgent = args.get("urgent", False)
    if not isinstance(urgent, bool):
        return {}, "notify_jack: urgent must be true or false"
    link, key = args["link"].strip(), args["dedupe_key"].strip()
    title, body = " ".join(args["title"].split()), " ".join(args["body"].split())
    if not _LINK_RE.match(link):
        return {}, "notify_jack: link must be an Action Item id <board>:<card>@<event> or a card id t_xxxxxxxx"
    if not _KEY_RE.match(key):
        return {}, "notify_jack: dedupe_key must be one short token (letters, digits, _ . : @ / -)"
    if len(title) > TITLE_MAX or len(body) > BODY_MAX:
        return {}, f"notify_jack: title is at most {TITLE_MAX} characters and body at most {BODY_MAX}"
    return {"link": link, "title": title, "body": body, "dedupe_key": key, "urgent": urgent}, None


def build_argv(script: Path, sender: str, clean: dict[str, Any], python: Path) -> list[str]:
    """The exact command, run on ``python`` (see ``sender_python``). ``--flag=value`` keeps a title or body
    that starts with ``-`` a value, not an option."""
    argv = [str(python), str(script), f"--sender={sender}", f"--link={clean['link']}",
            f"--title={clean['title']}", f"--body={clean['body']}", f"--dedupe-key={clean['dedupe_key']}"]
    if clean["urgent"]:
        argv.append("--urgent")
    argv.append("--json")
    return argv


def notify_jack(args: dict) -> str:
    """Validate, run the installed script as the session's own profile, return its JSON or a tool error."""
    from tools import kanban_tools as kt

    unknown = sorted(set(args) - set(NOTIFY_JACK_SCHEMA["parameters"]["properties"]))
    if unknown:  # includes ``sender``: the sender is never an argument
        return tool_error(f"notify_jack: unknown parameter(s): {', '.join(unknown)}. Nothing was sent.")
    clean, error = _validated(args)
    if error:
        return tool_error(error)
    script = script_path()
    if not script.is_file():
        return tool_error(f"notify_jack: {script} is missing: the assistant install (Web Push sender) has "
                          "not been done on this machine yet, so nothing was sent.")
    try:
        python = sender_python()
    except RuntimeError as exc:  # malformed PM install record: fail closed, never the bare store python
        return tool_error(f"notify_jack: dependency environment could not be selected: {exc}. Nothing was sent.")
    if not python.is_file():
        return tool_error(f"notify_jack: dependency environment interpreter is missing: {python}. "
                          "Nothing was sent.")
    # The sender is the session's profile, never an argument: the script rate limits per sender.
    sender = kt._persisted_identity()
    from tools.environments.local import hermes_subprocess_env

    try:
        # The script needs HOME and the kanban home to find the boards, never a provider key or bot token:
        # run it with the sanitized child env, not the gateway's whole environment.
        done = subprocess.run(build_argv(script, sender, clean, python), capture_output=True,
                              stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                              timeout=RUN_TIMEOUT, check=False, env=hermes_subprocess_env())
    except subprocess.TimeoutExpired:
        return tool_error(f"notify_jack: the sender did not finish within {RUN_TIMEOUT}s; it may or may not "
                          "have been delivered.")
    except OSError as exc:
        return tool_error(f"notify_jack: could not run the sender: {exc}")
    try:
        out = json.loads(done.stdout)
    except ValueError:
        out = None
    if not isinstance(out, dict):
        detail = (done.stderr or done.stdout or "").strip()[-300:]
        return tool_error(f"notify_jack: the sender exited {done.returncode} without a JSON answer: {detail}")
    if out.get("refused"):
        return tool_error(f"notify_jack refused: {out['refused']}. Nothing was sent.",
                          **{k: v for k, v in out.items() if k in ("retry_at", "retry_in_seconds")})
    return json.dumps(out)
