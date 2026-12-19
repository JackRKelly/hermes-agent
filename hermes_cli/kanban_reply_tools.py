"""Restrict the reserved worker to the installed draft helpers and scratch data."""
from __future__ import annotations

import json
import shlex
from pathlib import Path

from hermes_constants import get_default_hermes_root, get_hermes_home


def _scratch(workspace, value):
    # No subdirectories, executable files, symlinks or existing hard links.
    path = workspace / value
    if (path.parent != workspace or path.suffix not in {'.txt', '.json'} or path.is_symlink()
            or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1))):
        raise ValueError('not a scratch data file')
    return str(path)


def _command(workspace, command, source):
    # Never execute the original shell text. Select a trusted interpreter/script
    # and quote each argument afresh, including names and arbitrary reply text.
    root = get_default_hermes_root(home=get_hermes_home())
    python = root / 'hermes-agent' / 'venv' / 'bin' / 'python'
    executable, script, verb, *args = shlex.split(command)
    if executable not in ('python', 'python3') and Path(executable).expanduser() != python:
        raise ValueError('not a draft helper')
    script = Path(script).expanduser()
    if script.parent != root / 'scripts':
        raise ValueError('not installed')
    if (script.name, verb) == ('message_monitor.py', 'show'):
        # argparse accepts abbreviated flags; require the complete, fixed form
        # so a second output path can never redirect the last-messages write.
        key = source.partition(':')[2].rpartition(':')[0]
        if len(args) != 4 or args[:3] != ['--source-key', key, '--last-messages-file']:
            raise ValueError('expected source key and scratch output')
        args[3] = _scratch(workspace, args[3])
    elif script.name == 'action_item.py' and verb in ('emit-email', 'emit-message'):
        for index, flag in enumerate(args):
            if flag in ('--messages-file', '--draft-file', '--body-file', '--excerpt-file'):
                args[index + 1] = _scratch(workspace, args[index + 1])
    elif (script.name, verb) == ('reply_email.py', 'draft'):
        if not source.startswith('email:') or len(args) != 2 or args[0] != '--body-file':
            raise ValueError('expected email card and scratch body')
        args = ['--body-file', _scratch(workspace, args[1]), '--source', source]
    elif (script.name, verb) != ('email_monitor.py', 'show'):
        raise ValueError('not a draft operation')
    return shlex.join([str(python), str(script), verb, *args])


def draft_guard(workspace, source):
    """Bind scratch paths before the first turn; fail closed on malformed arguments."""
    workspace = Path(workspace).resolve(strict=True)

    def allowed(function):
        try:
            args = json.loads(function.arguments) if isinstance(function.arguments, str) else function.arguments
            if not isinstance(args, dict):
                return False
            if function.name == 'terminal':
                args = {'command': _command(workspace, args['command'], source), 'workdir': str(workspace)}
            elif function.name == 'write_file':
                args = {'path': _scratch(workspace, args['path']), 'content': args['content']}
            elif function.name == 'action_item_add':
                return args.get('kind') in ('send_message', 'send_email') and not {'card', 'board'} & args.keys()
            else:
                return function.name in ('skill_view', 'kanban_block', 'kanban_complete')
            function.arguments = json.dumps(args)
            return True
        except (ValueError, KeyError, IndexError, TypeError, OSError, RuntimeError):
            return False

    return allowed
