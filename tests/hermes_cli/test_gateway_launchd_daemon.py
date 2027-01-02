"""A system gateway must not revive its duplicate login agent."""
import plistlib
import subprocess
import sys
from types import SimpleNamespace

import pytest

from hermes_cli import gateway as gw, gateway_runtime_service as runtime, gateway_service_owner as owner
from hermes_cli.update_cmd_fleet import _restart_launchd_gateway_after_update


@pytest.fixture
def jobs(tmp_path, monkeypatch):
    home = tmp_path / 'profile'
    home.mkdir(mode=0o700)
    monkeypatch.setenv('HERMES_HOME', str(home))
    label = 'ai.hermes.gateway-' + runtime.service_suffix(home)
    monkeypatch.setattr(gw, 'get_launchd_label', lambda: label)
    agent = tmp_path / 'Library/LaunchAgents' / f'{label}.plist'
    agent.parent.mkdir(parents=True)
    monkeypatch.setattr(gw, 'get_launchd_plist_path', lambda: agent)
    daemon = tmp_path / 'LaunchDaemons' / agent.name
    daemon.parent.mkdir()
    monkeypatch.setattr(owner, 'LAUNCH_DAEMONS', daemon.parent, raising=False)
    daemon.write_bytes(plistlib.dumps({'Label': label}))
    job = SimpleNamespace(home=home, agent=agent, daemon=daemon, label=label, pid=123, signals=[])

    def run(argv, **kwargs):
        assert argv[:2] == ['launchctl', 'print']
        if argv[2] == f'system/{label}' and job.pid:
            return subprocess.CompletedProcess(argv, 0, f'state = running\n pid = {job.pid}\n')
        return subprocess.CompletedProcess(argv, 113, '')

    def drain(pid, *args, **kwargs):
        job.signals.append(pid)
        job.pid += 1
        return True

    monkeypatch.setattr(subprocess, 'run', run)
    monkeypatch.setattr(gw, '_request_gateway_self_restart', lambda pid: False)
    monkeypatch.setattr(gw, '_is_pid_ancestor_of_current_process', lambda pid: False)
    monkeypatch.setattr(gw, '_graceful_restart_via_sigusr1', drain)
    monkeypatch.setattr(gw, '_get_restart_exit_wait_budget', lambda: 10)
    return job


@pytest.mark.platforms('posix')
def test_client_respects_daemon_even_when_unloaded(jobs, monkeypatch):
    import pwd
    import time
    monkeypatch.setattr(pwd, 'getpwuid', lambda uid: SimpleNamespace(pw_dir=str(jobs.home.parent), pw_name='owner'))
    definition = {
        'Label': jobs.label,
        'EnvironmentVariables': {'HERMES_HOME': str(jobs.home), 'HERMES_SUPERVISED_CHILD': '1'},
        'ProgramArguments': [sys.executable, '-m', 'hermes_cli.main', 'gateway', 'run'],
    }
    jobs.agent.write_bytes(plistlib.dumps(definition))
    jobs.daemon.write_bytes(jobs.agent.read_bytes())
    deadline = time.monotonic() + 10
    service = runtime._launchd(jobs.home, deadline)
    assert service.running and not service.start_argv
    jobs.pid = None
    service = runtime._launchd(jobs.home, deadline)
    assert not service.running and not service.start_argv
    runtime.start_existing_gateway_service(service, deadline=deadline)
    definition['EnvironmentVariables']['HERMES_HOME'] = str(jobs.home / 'other')
    jobs.daemon.write_bytes(plistlib.dumps(definition))
    assert runtime._launchd(jobs.home, deadline).start_argv[1] == 'bootstrap'


@pytest.mark.parametrize('installed', [False, True])
def test_daemon_owns_lifecycle(jobs, installed, capsys, monkeypatch):
    if installed:
        jobs.agent.write_bytes(b'stale')
    monkeypatch.setattr(gw, 'generate_launchd_plist', lambda: pytest.fail('regenerated login agent'))
    for action in (gw.launchd_install, gw.refresh_launchd_plist_if_needed, gw.launchd_start,
                   gw.launchd_restart, gw.launchd_status):
        action()
        assert 'docs/hermes-boot-daemon.md' in capsys.readouterr().out
    assert jobs.signals == [123]
    assert jobs.agent.exists() == installed
    if installed:
        assert jobs.agent.read_bytes() == b'stale'


def test_update_restarts_and_verifies_daemon_without_agent(jobs):
    assert _restart_launchd_gateway_after_update() == ([jobs.label], [])
    assert jobs.signals == [123]
    assert not jobs.agent.exists()
    assert gw._locate_launchd_gateway_service(jobs.label) == ('system', 124)
    assert gw._probe_launchd_service_running()


def test_saved_update_pause_cannot_bootstrap_duplicate(jobs):
    from hermes_cli.update_cmd_posix_pause import _start_job
    _start_job({'label': jobs.label, 'domain': 'gui/501', 'plist': str(jobs.agent), 'pid': 456})
    assert jobs.signals == [123]
