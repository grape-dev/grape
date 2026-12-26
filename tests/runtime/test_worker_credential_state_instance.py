import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine import agent as agent_mod

TOKEN_A = "rtc_instance_a_token"
TOKEN_B = "rtc_instance_b_token"
STATE = agent_mod.CREDENTIAL_STATE_FILENAME


class FakeClient:
    def __init__(self, token):
        self.token = token


def _install_root(base, name):
    root = base / name
    (root / "data").mkdir(parents=True)
    (root / "VERSION").write_text("3.2.1", encoding="utf-8")
    return root


def _note(token):
    return agent_mod._note_credential_invalid(
        FakeClient(token), "dev-credstate", [{"name": "opencode"}], reason="401")


@pytest.fixture(autouse=True)
def _isolate_home(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPE_CONFIG_DIR", str(tmp_path / "grape-home"))
    monkeypatch.delenv("RUNTIME_INSTALL_DIR", raising=False)


def test_terminal_state_is_per_instance(monkeypatch, tmp_path):
    a = _install_root(tmp_path, "a")
    b = _install_root(tmp_path, "b")

    monkeypatch.setenv("RUNTIME_INSTALL_DIR", str(a))
    assert _note(TOKEN_A) is True
    assert (a / "data" / STATE).is_file()

    monkeypatch.setenv("RUNTIME_INSTALL_DIR", str(b))
    assert agent_mod._credential_terminal_state_for(TOKEN_A) is None


def test_second_instance_does_not_erase_first_terminal_state(monkeypatch, tmp_path):
    a = _install_root(tmp_path, "a")
    b = _install_root(tmp_path, "b")

    monkeypatch.setenv("RUNTIME_INSTALL_DIR", str(a))
    _note(TOKEN_A)
    monkeypatch.setenv("RUNTIME_INSTALL_DIR", str(b))
    _note(TOKEN_B)

    assert (a / "data" / STATE).is_file(), "A 的终态被 B 的写入覆盖/挪走"
    assert (b / "data" / STATE).is_file()
    monkeypatch.setenv("RUNTIME_INSTALL_DIR", str(a))
    assert agent_mod._credential_terminal_state_for(TOKEN_A) is not None
    assert agent_mod._credential_terminal_state_for(TOKEN_B) is None


def test_source_run_falls_back_to_cache_dir(monkeypatch, tmp_path):
    src_dir = tmp_path / "checkout"
    src_dir.mkdir()
    monkeypatch.setenv("RUNTIME_INSTALL_DIR", str(src_dir))
    assert str(agent_mod._credential_state_path()) == os.path.join(
        os.environ["GRAPE_CONFIG_DIR"], STATE)

    _note(TOKEN_A)
    assert (tmp_path / "grape-home" / STATE).is_file()


def test_clear_removes_the_instance_file(monkeypatch, tmp_path):
    a = _install_root(tmp_path, "a")
    b = _install_root(tmp_path, "b")
    monkeypatch.setenv("RUNTIME_INSTALL_DIR", str(a))
    _note(TOKEN_A)
    monkeypatch.setenv("RUNTIME_INSTALL_DIR", str(b))
    _note(TOKEN_B)

    monkeypatch.setenv("RUNTIME_INSTALL_DIR", str(a))
    agent_mod._clear_credential_terminal()
    assert not (a / "data" / STATE).exists()
    assert (b / "data" / STATE).is_file()
    assert agent_mod._credential_terminal_state_for(TOKEN_A) is None


def test_cloud_run_loop_persists_terminal_state_on_revoked(monkeypatch, tmp_path):
    import asyncio
    import json

    from src.domains.runtime.engine import agent, cloud_worker, worker_retire
    from src.domains.runtime.engine.client import CredentialRevokedError

    install = _install_root(tmp_path, "cw")
    monkeypatch.setenv("RUNTIME_INSTALL_DIR", str(install))
    monkeypatch.setattr(worker_retire, "retire_unit", lambda reason: True)

    async def _escaped(*_a, **_kw):
        raise CredentialRevokedError("/runtimes/x/heartbeat")

    monkeypatch.setattr(agent, "_run_loop", _escaped)

    class Client:
        token = TOKEN_A

    with pytest.raises(CredentialRevokedError):
        asyncio.run(cloud_worker._cloud_run_loop(
            Client(), ["rid-1"],
            {"poll_interval": 1, "heartbeat_interval": 1, "max_concurrent": 1},
            {"rid-1": "s-engine"}, [], "dev-host"))

    state_file = install / "data" / STATE
    assert state_file.is_file(), "401 退出路径未落终态 → 重启后闸门读不到，重放 401"
    import hashlib
    assert json.loads(state_file.read_text(encoding="utf-8"))["token_hash"] == \
        hashlib.sha256(TOKEN_A.encode()).hexdigest()


def test_cloud_worker_wires_the_state_channel():
    from src.domains.runtime.engine import cloud_worker
    src = open(cloud_worker.__file__, encoding="utf-8").read()
    assert "_startup_credential_guard(worker_key)" in src, "启动闸门未挂——终态文件对 cloud worker 永不生效"
    assert "_clear_credential_terminal()" in src, "注册成功未清终态——撤销后恢复的 token 会被永久拦住"
    for marker in ("templates = await client.get_templates()",
                   "ids, probe_url = await client.register("):
        i = src.rfind(marker)
        assert i > 0
        win = src[i:i + 900]
        assert "except CredentialRevokedError" in win, f"{marker}: 401 被当普通失败吞掉"
        assert "_note_credential_invalid(" in win, f"{marker}: 401 出口未落终态"


def test_all_terminal_state_readers_share_one_path_function():
    src = open(agent_mod.__file__, encoding="utf-8").read()
    for fn in ("_note_credential_invalid", "_credential_terminal_state_for",
               "_clear_credential_terminal"):
        start = src.index(f"def {fn}(")
        end = src.index("\ndef ", start + 1)
        body = src[start:end]
        assert "_credential_state_path(" in body, (
            f"{fn} 未走 _credential_state_path()——路径口径分叉，终态会写/读两处")
