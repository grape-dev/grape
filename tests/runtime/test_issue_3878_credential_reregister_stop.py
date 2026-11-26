"""Issue #3878：被撤权凭据（401/403）不再无限重注册——状态码分流 + 本地终态。

覆盖验收两类分支：
- 永久错误（401/403）：`_reregister_cycle` 落本地终态（幂等）+ ERROR 告警 + 上抛，
  claim 401 不再被兜底 except 吞掉（置全局事件、本轮停止、主循环退出）；
- 瞬时错误（网络/5xx 重试耗尽/其它 4xx）：维持 `ok=False` 退避语义，不落终态不上抛。

终态文件锚定 token sha256：换 token 自动失效；注册成功清除（自愈）；启动闸门
（`_startup_credential_guard`）命中即退出 42、零 HTTP。
"""
import asyncio
import hashlib
import json
import logging
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine import agent as agent_mod
from src.domains.runtime.engine.client import CredentialRevokedError


TOKEN = "rta_test3878_secret_token"
TOKEN_HASH = hashlib.sha256(TOKEN.encode()).hexdigest()


@pytest.fixture(autouse=True)
def _knobs(monkeypatch, tmp_path):
    """终态文件隔离：GRAPE_CONFIG_DIR 指向临时目录；全局事件复位。"""
    monkeypatch.setenv("GRAPE_CONFIG_DIR", str(tmp_path / "grape-home"))
    agent_mod._credential_revoked.clear()
    yield
    agent_mod._credential_revoked.clear()


def _state_file():
    return agent_mod._credential_state_path()


def _mk_engine(name):
    return {"name": name, "installed": True, "version": "1.0", "cli_path": "/bin/x"}


class FakeClient:
    """最小注册面：token + 可注入的 last_http_error（对齐 RuntimeClient 语义）。"""

    def __init__(self, token=TOKEN, last_http_error=None):
        self.token = token
        self.last_http_error = last_http_error


async def _cycle(client, reregister_fn, *, force=True, installed=None, device="dev-3878"):
    return await agent_mod._reregister_cycle(
        client, installed or [_mk_engine("opencode")], device,
        now=1000.0, last_reregister=0.0, last_fast_scan=0.0,
        force=force, reregister_fn=reregister_fn)


class TestPermanentBranch:
    def test_reregister_cycle_401_marks_terminal_and_raises(self, caplog):
        """401（CredentialRevokedError）→ 终态落盘 + ERROR 告警 + 上抛。"""
        async def revoked(client, installed, device_name, cli_version=""):
            raise CredentialRevokedError("/register")

        with caplog.at_level(logging.ERROR, logger="devops-bot"):
            with pytest.raises(CredentialRevokedError):
                asyncio.run(_cycle(FakeClient(), revoked))
        state = json.loads(_state_file().read_text(encoding="utf-8"))
        assert state["token_hash"] == TOKEN_HASH
        assert state["prefix"] == TOKEN[:10]
        assert state["device_name"] == "dev-3878"
        assert state["engines"] == ["opencode"]
        assert "401 credential revoked" in state["reason"]
        errors = [r for r in caplog.records
                  if agent_mod.RUNTIME_CREDENTIAL_INVALID in r.getMessage()]
        assert len(errors) == 1, "401 终态告警必须恰好一条"
        msg = errors[0].getMessage()
        assert "token_prefix=rta_test38" in msg and "device=dev-3878" in msg

    def test_reregister_cycle_403_marks_terminal_and_raises(self, caplog):
        """403（_request 回 None + last_http_error.status=403）→ 同 401 永久分支。"""
        async def rejected(client, installed, device_name, cli_version=""):
            client.last_http_error = {"status": 403, "text": "forbidden"}
            return None

        client = FakeClient()
        with caplog.at_level(logging.ERROR, logger="devops-bot"):
            with pytest.raises(CredentialRevokedError):
                asyncio.run(_cycle(client, rejected))
        state = json.loads(_state_file().read_text(encoding="utf-8"))
        assert "403 credential rejected" in state["reason"]
        assert any(agent_mod.RUNTIME_CREDENTIAL_INVALID in r.getMessage()
                   for r in caplog.records)

    def test_terminal_mark_is_idempotent(self, caplog):
        """同 token 重复命中 401：终态不重复写、告警不重复刷（daemon 重启循环降噪）。"""
        async def revoked(client, installed, device_name, cli_version=""):
            raise CredentialRevokedError("/register")

        client = FakeClient()
        with caplog.at_level(logging.ERROR, logger="devops-bot"):
            with pytest.raises(CredentialRevokedError):
                asyncio.run(_cycle(client, revoked))
            with pytest.raises(CredentialRevokedError):
                asyncio.run(_cycle(client, revoked))
        errors = [r for r in caplog.records
                  if agent_mod.RUNTIME_CREDENTIAL_INVALID in r.getMessage()]
        assert len(errors) == 1

    def test_claim_401_sets_event_and_exits_loop(self):
        """claim 401 不再被兜底 except 吞掉：置全局事件，主循环退出（CredentialRevokedError）。"""
        class ClaimRevokedClient(FakeClient):
            async def probe_tags(self, rid):
                return [], ""

            async def claim(self, rid, **kw):
                raise CredentialRevokedError(f"/runtimes/{rid}/tasks/claim")

            async def claim_by_tag(self, rid, tag, **kw):
                return None

            async def heartbeat(self, runtime_ids, **kw):
                return {"status": "ok"}

            async def reset_session(self):
                pass

        async def _run():
            await agent_mod._run_loop(
                ClaimRevokedClient(), [4], poll_interval=0.01, heartbeat_interval=999,
                max_concurrent=20, engine_by_rid={4: "opencode"},
                installed=[_mk_engine("opencode")], device_name="dev-3878")

        with pytest.raises(CredentialRevokedError):
            asyncio.run(asyncio.wait_for(_run(), timeout=2.0))
        assert agent_mod._credential_revoked.is_set()
        assert json.loads(_state_file().read_text(encoding="utf-8"))["token_hash"] == TOKEN_HASH


    def test_stale_last_http_error_without_request_is_not_permanent(self, caplog):
        """瞬时扫描返回 None 且不发请求：残留的旧 403 不得被误判为凭据失效。"""
        async def transient_scan(client, installed, device_name, cli_version=""):
            return None

        client = FakeClient(last_http_error={"status": 403, "text": "stale from heartbeat"})
        with caplog.at_level(logging.ERROR, logger="devops-bot"):
            state = asyncio.run(_cycle(client, transient_scan))
        assert state["ok"] is False
        assert not _state_file().exists(), "未刷新错误对象时不得落凭据终态"
        assert not any(agent_mod.RUNTIME_CREDENTIAL_INVALID in r.getMessage()
                       for r in caplog.records)


class TestTransientBranch:
    def test_network_error_keeps_backoff(self, caplog):
        """网络错误（status=0）：ok=False 落回退避，不落终态、不上抛、无告警。"""
        async def network_down(client, installed, device_name, cli_version=""):
            client.last_http_error = {"status": 0, "text": "retries exhausted"}
            return None

        client = FakeClient()
        with caplog.at_level(logging.ERROR, logger="devops-bot"):
            state = asyncio.run(_cycle(client, network_down))
        assert state["did"] is True and state["ok"] is False
        assert not _state_file().exists(), "网络错误不得落凭据终态"
        assert not any(agent_mod.RUNTIME_CREDENTIAL_INVALID in r.getMessage()
                       for r in caplog.records)

    def test_5xx_exhausted_keeps_backoff(self, caplog):
        """5xx 重试耗尽（_request 归并成 status=0）：同样维持退避语义。"""
        async def server_error(client, installed, device_name, cli_version=""):
            client.last_http_error = {"status": 0, "text": "http 502"}
            return None

        client = FakeClient()
        state = asyncio.run(_cycle(client, server_error))
        assert state["ok"] is False
        assert not _state_file().exists()

    def test_other_4xx_keeps_backoff(self, caplog):
        """其它 4xx（422 等）：契约外失败维持既有退避，不进永久分支。"""
        async def rejected(client, installed, device_name, cli_version=""):
            client.last_http_error = {"status": 422, "text": "unprocessable"}
            return None

        client = FakeClient()
        state = asyncio.run(_cycle(client, rejected))
        assert state["ok"] is False
        assert not _state_file().exists()


class TestTerminalStateLifecycle:
    def test_terminal_only_matches_same_token(self):
        """终态按 sha256 全 hash 匹配：换 token（重签）自动失效。"""
        async def revoked(client, installed, device_name, cli_version=""):
            raise CredentialRevokedError("/register")

        with pytest.raises(CredentialRevokedError):
            asyncio.run(_cycle(FakeClient(TOKEN), revoked))
        assert agent_mod._credential_terminal_state_for(TOKEN) is not None
        assert agent_mod._credential_terminal_state_for("rta_other_token") is None

    def test_clear_credential_terminal_after_success(self):
        """注册成功清除终态（服务端误判自愈通道）。"""
        agent_mod._note_credential_invalid(FakeClient(), "dev-3878", [_mk_engine("opencode")],
                                          reason="401 test")
        assert _state_file().exists()
        agent_mod._clear_credential_terminal()
        assert not _state_file().exists()
        assert agent_mod._credential_terminal_state_for(TOKEN) is None

    def test_startup_guard_blocks_matching_token(self, caplog):
        """启动闸门：同 token 命中终态（返回状态 dict），换 token 放行。"""
        agent_mod._note_credential_invalid(FakeClient(), "dev-3878", [_mk_engine("opencode")],
                                          reason="401 credential revoked")
        with caplog.at_level(logging.ERROR, logger="devops-bot"):
            hit = agent_mod._startup_credential_guard(TOKEN)
        assert isinstance(hit, dict) and "reason" in hit
        assert agent_mod._startup_credential_guard("rta_new_token") is None
        assert any(agent_mod.RUNTIME_CREDENTIAL_INVALID in r.getMessage()
                   for r in caplog.records)

    def test_startup_guard_passes_without_state(self):
        """无终态：闸门放行（不阻塞正常启动路径）。"""
        assert agent_mod._startup_credential_guard(TOKEN) is None


class TestExitPathsWireTerminalState:
    """源级守卫：两条 401 退出路径都必须落终态（否则 daemon 重启循环继续重放 401）。"""

    def test_startup_register_401_writes_terminal(self):
        import inspect
        src = inspect.getsource(agent_mod.main)
        assert "_startup_credential_guard(token)" in src, \
            "main() 必须在任何 HTTP 之前走启动闸门"
        assert src.count("_note_credential_invalid(") >= 2, \
            "启动注册 401 与 run_loop 401 两条退出路径都必须落终态"
        assert "401 credential revoked (startup register)" in src, \
            "启动注册 401 路径必须写终态（worker 停机期间被吊销的形态）"
        assert "credential revoked by server (run loop)" in src, \
            "run_loop 退出路径必须补写终态（幂等）"
        assert "_clear_credential_terminal()" in src, \
            "注册成功必须清除终态（自愈通道）"
