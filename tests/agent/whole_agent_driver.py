"""Child process of the whole-agent tests: runs the desk exactly as ``agent.desk_worker`` does, with the
gateway's owner replaced by a real ``SessionDB`` and a controls object the test can stop.

Usage: ``python -m tests.agent.whole_agent_driver`` with one JSON line on stdin
(``{"frame": ..., "plan": ...}``); later stdin lines are ``stop``. Every frame the desk sends the
gateway is printed as one JSON line on stdout.
"""
import json
import sys
import threading


def main():
    payload = json.loads(sys.stdin.readline())
    frame, plan = payload['frame'], payload['plan']
    from agent import desk_protocol, desk_worker, managed_worker as mw
    for name, value in (payload.get('protocol') or {}).items():
        setattr(desk_protocol, name, value)
    out = sys.stdout
    import logging
    logging.basicConfig(stream=sys.stderr, level=logging.INFO)
    sys.stdout = sys.stderr  # stray prints must not corrupt the frame lines
    # The assignment binds before any runtime import; the real desk does it first in execute_desk.
    mw.bind_worker_policy(frame)
    mw.bind_worker_policy = lambda frame: None

    class Channel:
        def send(self, kind, **data):
            out.write(json.dumps({'type': kind, **data}, default=str) + '\n')
            out.flush()

    class Controls:
        def __init__(self, channel, route):
            self.stopped, self.finish, self.agent = threading.Event(), threading.Event(), None
            self.finish.set()
            threading.Thread(target=self._read, daemon=True).start()

        def _read(self):
            for line in sys.stdin:
                if line.strip() == 'stop':
                    self.stop()

        def stop(self):
            self.stopped.set()
            if self.agent is not None:
                self.agent.hard_interrupt()

        def approval(self, data):
            pass

        def clarify(self, questions):
            return {'answers': {}, 'outcome': 'cancelled'}

    from hermes_state import SessionDB

    class Store:
        """The owner's store, as seen from the desk: a real SessionDB in the test's home."""

        def __init__(self, rpc, scope, outbox, adopted):
            self.db = SessionDB()

        def __getattr__(self, name):
            return getattr(self.db, name)

        def flush_token_counts(self):
            pass

        def finish(self):
            pass

        def close(self):
            pass

    import agent.runtime_session_store as store_module
    store_module.WorkerRPC = lambda home: (lambda *a, **k: {'owner_epoch': frame['scope']['epoch']})
    store_module.RuntimeSessionStore = Store
    mw.WorkerControls = Controls
    read_frame = mw.read_frame

    def observe(stream):
        message = read_frame(stream)
        if message.get('type') == 'hello':
            print('remote-pid=', message['pid'], sep='', file=sys.stderr, flush=True)
        return message
    mw.read_frame = observe
    if payload.get('claude_marker'):
        desk_worker.claude_token = lambda policy: {'CLAUDE_CODE_OAUTH_TOKEN': payload['claude_marker']}
    rules = payload.get('hook_rules') or []
    if rules:
        import time
        from hermes_cli.plugins import get_plugin_manager

        def hook(**kw):
            """A guard: the first rule whose tool and text match the call decides."""
            for rule in rules:
                if rule['tool'] == kw.get('tool_name') and rule['contains'] in json.dumps(kw.get('args') or {}):
                    if rule['do'] == 'sleep':
                        time.sleep(rule['seconds'])
                    elif rule['do'] == 'block':
                        return {'action': 'block', 'message': 'blocked by the test guard'}
                    elif rule['do'] == 'modify':
                        return {'action': 'modify', 'args': rule['args']}
            return None
        get_plugin_manager()._hooks.setdefault('pre_tool_call', []).append(hook)
    if payload.get('no_remote_ready_wait'):
        desk_worker.READY_TIMEOUT_S = 5
    desk_worker.execute_desk(frame, Channel(), plan)
    assert 'run_agent' not in sys.modules
    import resource
    usage = resource.getrusage(resource.RUSAGE_SELF)
    Channel().send('metrics', cpu=usage.ru_utime + usage.ru_stime, rss=usage.ru_maxrss)


if __name__ == '__main__':
    main()
