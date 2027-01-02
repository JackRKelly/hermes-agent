"""Fixtures for the whole-agent tests: a scripted model, a fake SSH program that starts a local
process, a placed card on a throwaway board, and the desk started as a child process."""
import json
import os
import queue
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_remote_commands as remote

REPO = Path(__file__).resolve().parents[2]


class Model(BaseHTTPRequestHandler):
    """OpenAI-style endpoint that answers from ``server.script``: a list of steps, each
    ``{'calls': [(name, args)]}`` or ``{'say': text}``. Session-title requests are answered aside."""

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        first = str((body.get('messages') or [{}])[0].get('content', ''))
        if 'messages' not in body or first.startswith('You name chat sessions'):
            step = {'say': 'Title'}
        else:
            self.server.requests.append(body)
            step = self.server.script.get() if not self.server.script.empty() else {'say': 'done'}
            if step.get('wait'):
                time.sleep(step['wait'])
        message = {'role': 'assistant', 'content': step.get('say')}
        finish = 'stop'
        if step.get('calls'):
            finish = 'tool_calls'
            message['tool_calls'] = [{'index': i, 'id': f'call_{len(self.server.requests)}_{i}', 'type': 'function',
                                      'function': {'name': n, 'arguments': json.dumps(a)}}
                                     for i, (n, a) in enumerate(step['calls'])]
        choice = {'index': 0, 'finish_reason': finish}
        frame = {'id': 'fake', 'model': body.get('model'), 'choices': [choice],
                 'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}}
        kind = 'application/json'
        if body.get('stream'):
            choice['delta'] = message
            payload = ('data: ' + json.dumps(frame) + '\n\ndata: [DONE]\n\n').encode()
            kind = 'text/event-stream'
        else:
            choice['message'] = message
            payload = json.dumps(frame).encode()
        try:
            self.send_response(200)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass


def start_model(steps):
    server = ThreadingHTTPServer(('127.0.0.1', 0), Model)
    server.requests, server.script = [], queue.Queue()
    for step in steps:
        server.script.put(step)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


FAKE_SSH = '''#!/bin/bash
# Stands in for ssh: drops the options and the target, then runs the command here, as another user would.
echo "$@" >> "${0%/*}/ssh-args"
while [[ $# -gt 0 && $1 != u@h ]]; do shift; done
shift
[[ -e "${0%/*}/ssh-down" ]] && exit 255
exec /bin/bash -c "$*"
'''


def install_fake_ssh(directory, monkeypatch):
    ssh = directory / 'ssh'
    ssh.write_text(FAKE_SSH)
    ssh.chmod(0o700)
    monkeypatch.setenv('PATH', str(directory) + os.pathsep + os.environ['PATH'])
    return ssh


def pids_gone(pids, timeout=20):
    """True once no process in *pids* is alive (a zombie its frozen parent cannot reap is dead)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        alive = []
        for pid in pids:
            state = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True,
                                   check=False).stdout.strip()
            if state and not state.startswith('Z'):
                alive.append(pid)
        if not alive:
            return True
        time.sleep(0.2)
    return False


class Desk:
    """The desk as a child process, with its gateway frames collected on a queue."""

    def __init__(self, frame, plan, *, protocol=None, env=None, **options):
        payload = {'frame': frame, 'plan': plan, 'protocol': protocol or {}, **options}
        self.process = subprocess.Popen([sys.executable, '-m', 'tests.agent.whole_agent_driver'], cwd=REPO,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True, env={**os.environ, 'PYTHONPATH': str(REPO), **(env or {})})
        self.frames, self.errors = [], []
        self.process.stdin.write(json.dumps(payload) + '\n')
        self.process.stdin.flush()
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=lambda: self.errors.extend(self.process.stderr), daemon=True).start()

    def _read(self):
        for line in self.process.stdout:
            try:
                self.frames.append(json.loads(line))
            except ValueError:
                self.errors.append(line)

    def tail(self, limit=5000):
        """The desk's and the remote's stderr without their routine INFO lines."""
        lines = [line for line in self.errors if not line.startswith(('INFO:hermes_cli.plugins', 'DEBUG:'))]
        return ''.join(lines)[-limit:]

    def stop(self):
        self.process.stdin.write('stop\n')
        self.process.stdin.flush()

    def wait(self, kind, timeout=120):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for frame in self.frames:
                if frame['type'] == kind:
                    return frame
            if self.process.poll() is not None and not any(f['type'] == kind for f in self.frames):
                time.sleep(0.3)
                if not any(f['type'] == kind for f in self.frames):
                    raise AssertionError(f'desk ended without {kind}: {self.tail()}')
            time.sleep(0.1)
        raise AssertionError(f'no {kind} frame in {timeout}s: {self.tail()}')

    def finish(self, timeout=60):
        self.process.stdin.close()
        self.process.wait(timeout=timeout)

    def remote_pids(self, timeout=30):
        """Pids of the remote agent(s) the desk reported (the driver logs each ``hello``)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            pids = [int(line.split('=')[1]) for line in self.errors if line.startswith('remote-pid=')]
            if pids:
                return pids
            time.sleep(0.1)
        raise AssertionError(f'no remote pid: {self.tail()}')


def place_card(conn, db, tmp_path, there, monkeypatch, title='placed card', config=None):
    """Create, claim and place one card on the fake machine 'mac'; returns ``(task, run, claimed)``."""
    task = kb.create_task(conn, title=title, assignee='review', body='do the work')
    kb.recompute_ready(conn)
    run = kb.claim_task(conn, task).current_run_id
    claimed = kb.get_task(conn, task)
    cfg = config or dict(enabled=True, profiles=['review'], prepare='helper', github_token_env='TEST_REMOTE_TOKEN',
                         machines=[dict(name='mac', host='h', user='u', max_running=2)])
    with monkeypatch.context() as m:
        m.setattr(subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess(
            a, 0, json.dumps(dict(cwd=str(there), env={'LABEL': 'placed'}))))
        m.setattr(remote, '_config', lambda: cfg)
        remote.prepare_run(dict(task_id=task, run_id=run), db)
    return task, run, claimed


@pytest.fixture
def placed(tmp_path, monkeypatch):
    """A claimed card on a throwaway board, already placed on 'the other machine' (a folder)."""
    from tests.gateway.test_managed_turn_contract import assignment
    for name in ('HERMES_KANBAN_DB', 'HERMES_KANBAN_BOARD', 'HERMES_DELEGATED_CHILD'):
        monkeypatch.delenv(name, raising=False)
    for name in ('HERMES_KANBAN_HOME', 'HERMES_HOME', 'HOME'):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv('HERMES_PROFILE', 'review')
    monkeypatch.setattr(remote, 'get_default_hermes_root', lambda: tmp_path)
    install_fake_ssh(tmp_path, monkeypatch)
    there, work, home = tmp_path / 'there', tmp_path / 'work', tmp_path / 'remote-home'
    for folder in (there, work, home):
        folder.mkdir()
    model = start_model([])
    kb.create_board('owned')
    with remote.connect_closing(board='owned') as conn:
        db = conn.execute('PRAGMA database_list').fetchone()[2]
        task, run, claimed = place_card(conn, db, tmp_path, there, monkeypatch)
        frame, _ = assignment(tmp_path, monkeypatch)
        context = dict(task_id=task, run_id=run, db=db, board='owned', profile='review', workspace=str(work),
                       workspaces_root=str(tmp_path), claim_lock=claimed.claim_lock, branch=None, tenant=None,
                       goal_mode=False, max_runtime_seconds=None, skills=[], context='test')
        config = {'model': {'provider': 'custom', 'base_url': f'http://127.0.0.1:{model.server_port}/v1',
                            'default': 'fixture'}, 'providers': {}, 'fallback_providers': [],
                  'approvals': {'mode': 'off'}}
        request = json.loads(frame['policy']['request_json'])
        request['base_url'] = config['model']['base_url']
        frame['policy'].update(source='kanban', platform='cli', ignore_user_config=False, cwd=str(work),
                               config_json=json.dumps(config), request_json=json.dumps(request),
                               kanban_json=json.dumps(context),
                               toolsets=['terminal', 'file', 'code_execution', 'kanban', 'memory', 'skills',
                                         'session_search', 'delegation', 'browser'])
        frame.update(ignore_user_config=False, home=str(tmp_path))
        frame['scope']['profile_id'] = str(tmp_path)
        plan = dict(machine='mac', host='h', user='u', cwd=str(there), env={'LABEL': 'placed'},
                    python=sys.executable, repo=str(REPO), home=str(home))
        from hermes_state import SessionDB
        SessionDB(tmp_path / 'state.db').create_session('sid', source='kanban')
        yield dict(conn=conn, db=db, task=task, run=run, frame=frame, plan=plan, model=model, there=there,
                   work=work, tmp=tmp_path, home=home, context=context)
    model.shutdown()
