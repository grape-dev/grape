"""凭据终态文件的实例隔离：同机多 worker 实例（不同 token）互不覆盖。

缺陷：终态文件原本恒在 `~/.grape`，机器级单份。实例 A 401 落终态后自杀，
实例 B 再落终态会整文件覆盖 A 的记录；A 被 daemon/看门狗拉起时读到的是 B 的
hash，判「未失效」→ 重放 401。释放口径：终态跟安装根走（有 VERSION 的安装
形态落 `<install>/data/`），源码裸跑才回退 `~/.grape`。

红证：把 `_credential_state_path()` 换回 `cache_dir()/CREDENTIAL_STATE_FILENAME`，
`test_second_instance_does_not_erase_first_terminal_state` 即红。
"""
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
    """模拟 install-worker.sh 的安装形态：<install>/VERSION + <install>/data。"""
    root = base / name
    (root / "data").mkdir(parents=True)
    (root / "VERSION").write_text("3.2.1", encoding="utf-8")
    return root


def _note(token):
    return agent_mod._note_credential_invalid(
        FakeClient(token), "dev-credstate", [{"name": "opencode"}], reason="401")


@pytest.fixture(autouse=True)
def _isolate_home(monkeypatch, tmp_path):
    """兜底路径也隔离：任何用例都不写真实 ~/.grape。"""
    monkeypatch.setenv("GRAPE_CONFIG_DIR", str(tmp_path / "grape-home"))
    monkeypatch.delenv("RUNTIME_INSTALL_DIR", raising=False)


def test_terminal_state_is_per_instance(monkeypatch, tmp_path):
    """A 落终态不影响 B：B 的 token 读不到终态。"""
    a = _install_root(tmp_path, "a")
    b = _install_root(tmp_path, "b")

    monkeypatch.setenv("RUNTIME_INSTALL_DIR", str(a))
    assert _note(TOKEN_A) is True
    assert (a / "data" / STATE).is_file()

    monkeypatch.setenv("RUNTIME_INSTALL_DIR", str(b))
    assert agent_mod._credential_terminal_state_for(TOKEN_A) is None


def test_second_instance_does_not_erase_first_terminal_state(monkeypatch, tmp_path):
    """本缺陷核心断言：A 写终态 → B 再写 → A 重启仍命中自己的终态。

    机器级单份文件的旧实现下，B 的 os.replace 会把 A 的记录整文件抹掉，这里红。
    """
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
    """无安装形态（没有 VERSION）→ 维持 ~/.grape（GRAPE_CONFIG_DIR 覆盖）语义。"""
    src_dir = tmp_path / "checkout"
    src_dir.mkdir()
    monkeypatch.setenv("RUNTIME_INSTALL_DIR", str(src_dir))
    assert str(agent_mod._credential_state_path()) == os.path.join(
        os.environ["GRAPE_CONFIG_DIR"], STATE)

    _note(TOKEN_A)
    assert (tmp_path / "grape-home" / STATE).is_file()


def test_clear_removes_the_instance_file(monkeypatch, tmp_path):
    """注册成功清除终态——清的是本实例那一份，别的实例文件不受影响。"""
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
    """cloud worker 的 claim/心跳/执行期 401 必须落盘终态。

    这是终态通道唯一被行使的一侧：只写不读、或只读不写，重启闸门都形同虚设——
    daemon/看门狗把同一条 401 再打一轮，直到按地址鉴权预算把来源 ban 掉。
    旧实现（_cloud_run_loop 只有 try/finally）下本用例红：异常穿出、文件不存在。
    """
    import asyncio
    import json

    from src.domains.runtime.engine import agent, cloud_worker, worker_retire
    from src.domains.runtime.engine.client import CredentialRevokedError

    install = _install_root(tmp_path, "cw")
    monkeypatch.setenv("RUNTIME_INSTALL_DIR", str(install))
    # 本用例的主体是终态落盘；退役动作另有 test_worker_retire 覆盖，这里必须挡掉，
    # 否则会真的 disable 掉跑测试的那个 unit（见 tests/runtime/conftest.py 守卫）。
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
    """cloud worker 必须同时挂上闸门（读）与各 401 出口的落盘（写）。

    只加写不挂闸门 = 文件永远是死数据；只挂闸门不加写 = 闸门永远不命中。
    """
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
    """写/读/清三处必须共用同一路径函数——分叉一处即读到旧位置、终态失明。"""
    src = open(agent_mod.__file__, encoding="utf-8").read()
    for fn in ("_note_credential_invalid", "_credential_terminal_state_for",
               "_clear_credential_terminal"):
        start = src.index(f"def {fn}(")
        end = src.index("\ndef ", start + 1)
        body = src[start:end]
        assert "_credential_state_path(" in body, (
            f"{fn} 未走 _credential_state_path()——路径口径分叉，终态会写/读两处")
