"""Restrict the reserved worker to the installed draft helpers and scratch data."""
from __future__ import annotations

import json
import re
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


# Exact flags each emit verb may use: None = plain value, True = scratch data file. argparse
# also accepts `--flag=value` and unique prefixes (`--messages` for `--messages-file`), which
# would slip past a token match, so anything outside this table is refused, never parsed.
_COMMON = ('account', 'ask', 'why', 'risk', 'risk-note', 'deadline', 'last-inbound-at', 'title', 'summary', 'then')
_EMIT_FLAGS = {
    'emit-email': {**dict.fromkeys(_COMMON + ('thread', 'draft', 'from-name', 'from-email', 'to', 'cc', 'bcc',
                                               'subject', 'attachment')),
                   'body-file': True, 'excerpt-file': True},
    'emit-message': {**dict.fromkeys(_COMMON + ('channel', 'conversation', 'contact-handle', 'contact-name',
                                                'contact-team', 'recipient', 'draft-ref')),
                     'messages-file': True, 'draft-file': True},
}


def _flags(args, table, scratch):
    # `--tool-args` is the only valueless flag; every other flag takes exactly one value.
    out, index = [], 0
    while index < len(args):
        flag = args[index]
        name = flag[2:] if flag.startswith('--') else ''
        if name == 'tool-args':
            out.append(flag)
            index += 1
            continue
        if name not in table or index + 1 >= len(args) or args[index + 1].startswith('-'):
            raise ValueError('flag not allowed')
        out += [flag, scratch(args[index + 1]) if table[name] else args[index + 1]]
        index += 2
    return out


def _redraft_args(workspace, args, source):
    if len(args) != 4 or args[1:3] != ['draft', '--body-file']:
        raise ValueError('expected draft and scratch body')
    # The customer may write again during this run; account and thread still bind the card.
    card = source.split(':')
    target = args[0].split(':')
    if (len(card) != 4 or card[0] != 'email' or len(target) != 4 or target[:3] != card[:3]
            or not re.fullmatch('[0-9a-f]+', target[3])):
        raise ValueError('expected a message in the card email thread')
    return [args[0], 'draft', '--body-file', _scratch(workspace, args[3])]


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
    elif script.name == 'action_item.py' and verb in _EMIT_FLAGS:
        args = _flags(args, _EMIT_FLAGS[verb], lambda value: _scratch(workspace, value))
    elif (script.name, verb) == ('reply_email.py', '--source'):
        args = _redraft_args(workspace, args, source)
    elif (script.name, verb) == ('reply_email.py', 'draft'):
        # A retry may replay the exact suffix we added to the tool history.
        if args[2:] == ['--source', source]:
            args = args[:2]
        if not source.startswith('email:') or len(args) != 2 or args[0] != '--body-file':
            raise ValueError('expected email card and scratch body')
        args = ['--body-file', _scratch(workspace, args[1]), '--source', source]
    elif (script.name, verb) == ('email_monitor.py', 'show'):
        # Read only the inbound message that created this card, never another mailbox item.
        kind, account, _thread, message = (source.split(':') + [''] * 4)[:4]
        if kind != 'email' or not message or args[:4] != ['--account', account, '--message', message] \
                or args[4:] not in ([], ['--thread']):
            raise ValueError('expected the card email')
    else:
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
