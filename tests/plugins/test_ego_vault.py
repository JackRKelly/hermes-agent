"""Exercise the registered tool against an executable ego double, including its stdin JS."""

import json
import os
import threading
from unittest.mock import Mock

import pytest

from agent import browser_page_registry, vault_backends
from agent.memory_provider import spawn_context_thread
from agent.vault_backends.base import LoginBackend
from agent.vault_login_classifier import LoginControl, classify_otp_controls
from agent.vault_store import VaultItemMeta
from hermes_cli.plugins import PluginManager
from hermes_constants import get_scratch_dir
from tools import browser_vault_tool as vault
from tools.registry import registry

_PASSWORD = "fake-only-ego-74682"
_CODE = "836127"
_ARGS = {"action": "fill", "space": 'sign "in"', "page": "p1", "handle": "login"}

# Execute the actual stdin program. Only record booleans/events, never the expression.
_FAKE = r'''#!/usr/bin/env node
const fs = require('node:fs'), path = require('node:path');
const log = event => fs.appendFileSync(__dirname + '/events', event + '\n');
const script = fs.readFileSync(0, 'utf8');
const mode = fs.readFileSync(__dirname + '/mode', 'utf8');
const surface = JSON.stringify([process.argv, process.env, script]);
log('started');
if (['fake-only-ego-74682', '836127', 'sentinel-key', 'OP_SERVICE_ACCOUNT_TOKEN'].some(s=>surface.includes(s))) log('leak');
if (mode === 'offline') process.exit(1);
if (mode === 'hang') {log(process.pid); setInterval(()=>{}, 1000); return;}
const promises = require('node:fs/promises');
const read = promises.readFile;
promises.readFile = async (file, ...rest) => {
  log('read');
  const s = fs.statSync(file);
  if (!s.isFIFO() || (s.mode & 511) !== 384 || (fs.statSync(path.dirname(file)).mode & 511) !== 448) log('unsafe');
  return read(file, ...rest);
};
require('node:module').syncBuiltinESMExports();
async function useTaskSpace(name) {
  if (name !== 'sign "in"' || mode === 'missing-space') throw Error('missing');
  return {
    ownership: mode === 'user' ? 'agentDelegatedToUser' : 'agent',
    tabs: async () => mode === 'missing-page' ? [] : [{label:'p1'}],
    page: label => ({evaluate: async expr => {
      if (label !== 'p1') throw Error('wrong page');
      if (expr === 'window.location.href') return mode === 'wrong' ? 'https://other.example/' : 'https://site.example/login';
      if (expr.includes('fake-only-ego-74682') || expr.includes('836127')) {
        log(expr.includes('836127') ? 'otp' : 'password');
        if (mode === 'navigate') return require('node:vm').runInNewContext(expr, {window:{location:{origin:'https://other.example'}}});
        if (mode === 'error') {console.error(expr); console.log(expr); throw Error(expr);}
        if (mode === 'timeout') {console.log(expr); setInterval(()=>{}, 1000); return new Promise(()=>{});}
        return JSON.stringify({filled:1});
      }
      return JSON.stringify(mode === 'frame' ? [] : [{type:'password',index:0},{type:'text',name:'totpPin',label:'Enter code',index:1}]);
    }})
  };
}
new (Object.getPrototypeOf(async()=>{}).constructor)('useTaskSpace', script)(useTaskSpace);
'''


class FakeManager(LoginBackend):
    name = "fake"

    def resolve_password(self, handle):
        return _PASSWORD

    def list_items(self):
        return [VaultItemMeta(kind, kind, kind, "https://site.example", "") for kind in ("login", "payment", "address")]

    def get_meta(self, handle):
        return next((m for m in self.list_items() if m.id == handle), None)


@pytest.fixture()
def ego(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text("plugins:\n  enabled: [ego_vault]\n")
    manager = PluginManager()
    manager.discover_and_load()
    plugin = manager._plugins["ego_vault"]
    assert plugin.enabled and plugin.manifest.source == "bundled"
    assert plugin.module is not None
    assert registry.get_toolset_for_tool("ego_vault") == "ego_vault"
    transport = plugin.module.transport
    monkeypatch.setattr(transport, "user_local_bin", lambda: (str(tmp_path),))
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "sentinel-key")
    monkeypatch.setenv("OPENAI_API_KEY", "sentinel-key")
    exe = tmp_path / "ego-browser"
    exe.write_text(_FAKE)
    exe.chmod(0o700)
    backend = FakeManager()
    backend.resolve_password = Mock(wraps=backend.resolve_password)
    backend.resolve_otp = Mock(return_value=_CODE)
    monkeypatch.setattr(vault_backends, "backend_for_handle", lambda handle: backend)
    events = tmp_path / "events"
    events.touch()

    def call(mode="ok", **args):
        (tmp_path / "mode").write_text(mode)
        raw = registry.dispatch("ego_vault", {**_ARGS, **args}, task_id="normal")
        assert isinstance(raw, str)
        assert plugin.module._target.get() is None
        assert not list(get_scratch_dir().glob("ego-vault-*"))
        assert not any(s in raw + caplog.text for s in (_PASSWORD, _CODE, "sentinel-key"))
        assert not {"unsafe", "leak"}.intersection(events.read_text().splitlines())
        return json.loads(raw)

    yield call, events, backend, transport
    browser_page_registry._reset_for_tests()


def test_totp_pin_not_generic_codes():
    names = ["totpPin", "postcode", "promo-code", "country-code"]
    inputs = [LoginControl("", 0, i, "Enter code", name, "text") for i, name in enumerate(names)]
    assert [item.control.name for item in classify_otp_controls(inputs)] == ["totpPin"]


def test_bundled_but_not_enabled_by_default(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    manager = PluginManager()
    manager.discover_and_load()
    assert not manager._plugins["ego_vault"].enabled


@pytest.mark.platforms("posix")
class TestEgo:
    @pytest.mark.parametrize("action,event", [("fill", "password"), ("enter_code", "otp")])
    def test_fill_and_navigation(self, ego, action, event):
        call, events, backend, _ = ego
        assert call("wrong", action=action)["error_type"] == "origin_mismatch"
        backend.resolve_password.assert_not_called()
        backend.resolve_otp.assert_not_called()
        assert call("navigate", action=action)["error_type"] == "origin_changed"
        assert call(action=action) == {"success": True}
        assert events.read_text().splitlines().count(event) == 2
        assert "read" in events.read_text()

    @pytest.mark.parametrize("mode", ["user", "missing-space", "missing-page", "offline", "missing-binary"])
    def test_unavailable(self, ego, mode):
        call, events, backend, _ = ego
        if mode == "missing-binary":
            (events.parent / "ego-browser").unlink()
        assert call(mode)["success"] is False
        assert "read" not in events.read_text()
        backend.resolve_password.assert_not_called()

    @pytest.mark.parametrize("action", ["fill", "enter_code"])
    def test_login_only(self, ego, action):
        call, events, _, _ = ego
        for handle in ("payment", "address", "unknown", ""):
            assert call(action=action, handle=handle)["success"] is False
        assert not events.read_text()

    def test_no_fields_or_code(self, ego):
        call, _, backend, _ = ego
        assert "No login form fields" in call("frame")["error"]
        backend.resolve_password.assert_not_called()
        backend.resolve_otp.return_value = None
        assert call(action="enter_code")["error_type"] == "prompt_unavailable"

    @pytest.mark.parametrize("mode", ["hang", "timeout", "error"])
    def test_failures(self, ego, mode, monkeypatch):
        call, events, _, transport = ego
        monkeypatch.setattr(transport, "_TIMEOUT", 2)
        if mode == "hang":
            monkeypatch.setattr(transport, "_WRITE_TIMEOUT", 0.2)
        assert call(mode)["success"] is False
        if mode == "hang":
            with pytest.raises(ProcessLookupError):
                os.kill(int(events.read_text().splitlines()[-1]), 0)
        else:
            assert "password" in events.read_text()

    def test_exception_and_normal_browser(self, ego, monkeypatch):
        call, events, backend, _ = ego
        backend.resolve_password.side_effect = RuntimeError(_PASSWORD)
        assert call()["success"] is False
        before = events.read_text()
        supervisor = Mock(return_value=None)
        monkeypatch.setattr(vault, "_ensure_supervisor", supervisor)
        assert not json.loads(vault.browser_vault_fill("login", task_id="normal"))["success"]
        supervisor.assert_called_with("normal")
        assert events.read_text() == before

    def test_child_error_is_not_chained(self, ego, caplog):
        _, events, _, transport = ego
        (events.parent / "mode").write_text("error")
        with pytest.raises(RuntimeError, match="^Ego page unavailable$") as caught:
            transport.evaluate(_ARGS["space"], "p1", _PASSWORD, secret=True)
        assert caught.value.__context__ is None
        assert _PASSWORD not in caplog.text
        assert "password" in events.read_text()
        assert not list(get_scratch_dir().glob("ego-vault-*"))

    def test_parallel_targets(self, ego, monkeypatch):
        _, _, _, transport = ego
        barrier = threading.Barrier(2, timeout=5)
        seen = {}

        def evaluate(space, label, expression, *, secret):
            barrier.wait()
            seen[threading.current_thread().name] = (space, label)
            return "https://other.example/"

        monkeypatch.setattr(transport, "evaluate", evaluate)
        threads = [spawn_context_thread(registry.dispatch, name=k, args=("ego_vault", {**_ARGS, "space": k, "page": k}))
                   for k in ("a", "b")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert seen == {"a": ("a", "a"), "b": ("b", "b")}
