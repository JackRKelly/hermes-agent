import json
import subprocess
from unittest.mock import MagicMock

import pytest

from tools import terminal_scope
from tools.environments import ssh


def test_ssh_command_scope(tmp_path, monkeypatch, caplog):
    from tools.terminal_tool import _get_env_config
    from tools.terminal_tool_backends import _build_ssh_env, _ssh_config_from_config
    from tools.environments.local import build_subprocess_env
    monkeypatch.setattr(ssh, '_ensure_ssh_available', lambda: None)
    monkeypatch.setattr(ssh.SSHEnvironment, '_establish_connection', lambda self: None)
    monkeypatch.setattr(ssh.SSHEnvironment, '_detect_remote_home', lambda self: '/home/test')
    monkeypatch.setattr(ssh.SSHEnvironment, 'init_session', lambda self: None)
    monkeypatch.setattr(ssh, 'FileSyncManager', MagicMock(side_effect=AssertionError))
    monkeypatch.setattr(ssh, '_load_hermes_env_vars', lambda: {'TEST_REMOTE_TOKEN': 'dummy-value'})
    popen = MagicMock()
    monkeypatch.setattr(ssh, '_popen_bash', popen)
    scope = dict(TERMINAL_ENV='ssh', TERMINAL_SSH_HOST='host', TERMINAL_SSH_USER='user',
                 TERMINAL_SSH_TOKEN_NAME='TEST_REMOTE_TOKEN', TERMINAL_SSH_EXPORTS='{"LABEL":"a b"}')
    terminal_scope._apply_terminal_mapping(scope, {'ssh_sync_files': False})
    token = terminal_scope.set_terminal_scope(scope)
    try:
        config = _ssh_config_from_config(_get_env_config())
        env = _build_ssh_env(cwd='/work', timeout=30, ssh_config=config)
        env.control_dir = tmp_path
        env._before_execute()
        env._run_bash('true')
        argv = popen.call_args.args[0]
        assert 'SendEnv=LC_HERMES_GH_TOKEN' in argv and 'LABEL=a b' in argv[-1]
        assert popen.call_args.kwargs['env']['LC_HERMES_GH_TOKEN'] == 'dummy-value'
        assert argv[argv.index('user@host') + 1] == 'export GH_TOKEN="$LC_HERMES_GH_TOKEN"; unset LC_HERMES_GH_TOKEN;'
        assert 'dummy-value' not in str(argv) + caplog.text
        assert build_subprocess_env().get('GH_TOKEN') != 'dummy-value'
        from tools.environments.base_session_env import _export_dump_excluding_session_vars
        path = tmp_path / 'snapshot'
        script = _export_dump_excluding_session_vars(str(path), env._snapshot_excluded_passthrough_names())
        subprocess.run(['bash', '-c', script], env=dict(GH_TOKEN='dummy-value', LC_HERMES_GH_TOKEN='dummy-value'), check=True)
        assert 'dummy-value' not in path.read_text()
        env.cleanup()
    finally:
        terminal_scope.reset_terminal_scope(token)


@pytest.mark.parametrize('status,allowed', [('missing', True), ('ok', False), ('env_unavailable', False)])
def test_backend_only_write_guard(monkeypatch, tmp_path, status, allowed):
    from tools import file_tools as files
    path = tmp_path / 'sample.txt'
    if allowed:
        path.write_text('local only')
    ops = MagicMock()
    monkeypatch.setattr(terminal_scope, 'get_terminal_scope', lambda: {'TERMINAL_SSH_TOKEN_NAME': 'TEST_REMOTE_TOKEN'})
    ops._probe_regular_file.return_value = (0, status)
    ops.write_file.return_value.to_dict.return_value = {'success': True}
    monkeypatch.setattr(files, '_get_file_ops', lambda task: ops)
    monkeypatch.setattr(files, '_file_ops_uses_host_paths', lambda _: False)
    result = json.loads(files.write_file_tool(str(path), 'test', task_id='remote'))
    assert ops.write_file.called is allowed, result
    assert ('error' not in result) is allowed
