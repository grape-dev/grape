"""Issue #6605 — RepoBotToken 读路径 schema 守卫（rc 契约列 / legacy 物理列）。

合同（对应 docs/issue-6605/plan.md S2，实现前应全红）：

1. rc 契约列缺失（跨域视图快照漂移/关系缺失）→ **不发 rc 查询**、一次性 ERROR
   （含表/缺列/修复命令）、source 标记 schema 缺失态（不入缓存——不自愈冻结）；
2. legacy 回落命中的前提下 rc schema 缺失 → 仍可用（数据可用性优先），source
   独立标记、不入缓存；
3. 探测 probe_ok=False（探测自身失败）或端口未提供该原语 → 读路径行为零变化
   （照常尝试 rc 读，不拦截）；
4. mgmt public 的 legacy 物理列缺失 → 不发 legacy SQL、返回空（一次性 WARNING）。
"""
import logging
import uuid

import pytest

import src.kernel.token_resolver as tr
from src.kernel.ports import vcs_provider as _vcs_provider

_NS = "x6605"


def _rk(tag=""):
    return f"gitcode:{_NS}{tag}{uuid.uuid4().hex[:8]}/repo"


def _strategy(rk):
    return tr.RepoBotToken(_vcs_provider.create_provider_from_repo_key(rk))


@pytest.fixture(autouse=True)
def _reset():
    tr.reset_rc_schema_guard()
    yield
    tr.reset_rc_schema_guard()


class _FakeTokens:
    def __init__(self, state):
        self._state = state

    def get_repo_credential_meta(self, repo_key, cred_type):
        self._state["rc_reads"] += 1
        if self._state.get("rc_raise"):
            raise RuntimeError("rc read must not be issued")
        if cred_type != "bot" or not self._state.get("rc"):
            return None
        return {"value": self._state["rc"], "id": "rc-id-1"}

    def get_host_user_id(self, repo_key):
        return ""

    def repo_secret_decrypt(self, raw):
        return raw


class _FakeRepos:
    def __init__(self, state):
        self._state = state

    def repo_bot_token_from_legacy_column_any(self, repo_key, column):
        self._state["legacy_reads"] += 1
        return self._state.get("legacy") or ""

    def repo_bot_token_status_any(self, repo_key):
        return ""

    def set_repo_bot_token_status_any(self, repo_key, status):
        return True


def _wire(monkeypatch, state, ready):
    state.setdefault("rc_reads", 0)
    state.setdefault("legacy_reads", 0)
    monkeypatch.setattr(tr, "_tokens", _FakeTokens(state))
    monkeypatch.setattr(tr, "_repos", _FakeRepos(state))
    monkeypatch.setattr(tr, "_rc_schema_probe_impl",
                        lambda: ready)
    import src.kernel.persistence.credential_usage_log as cul
    monkeypatch.setattr(cul, "log_usage", lambda *a, **kw: None)
    tr.invalidate_repo_bot_token_cache()
    return state


def _ready_ok():
    return {"ready": True, "missing": [], "probe_ok": True}


def test_rc_schema_missing_skips_rc_sql_and_warns_once(monkeypatch, caplog):
    caplog.set_level(logging.ERROR, logger="devops-bot")
    rk = _rk("a")
    state = _wire(monkeypatch, {"legacy": ""}, {"ready": False, "missing": ["cred_type", "id"], "probe_ok": True})
    token, source, _cred = _strategy(rk)._resolve_bot_token(rk, "bot_gitcode_token")
    assert token == "" and source == "rc_schema_missing"
    assert state["rc_reads"] == 0, "rc SQL 不得发出"
    errs = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errs) == 1
    msg = errs[0].getMessage()
    assert "grape_t_repo_credentials" in msg and "cred_type" in msg
    assert "202611220001" in msg
    assert "domain_view_freshness" in msg
    # 每进程一条：再解析不新增告警
    _strategy(rk)._resolve_bot_token(rk, "bot_gitcode_token")
    assert len([r for r in caplog.records if r.levelname == "ERROR"]) == 1


def test_rc_schema_missing_legacy_hit_not_cached(monkeypatch):
    rk = _rk("b")
    _wire(monkeypatch, {"legacy": "legacy-secret"}, {"ready": False, "missing": ["cred_type"], "probe_ok": True})
    strat = _strategy(rk)
    token, source, _cred = strat._resolve_bot_token(rk, "bot_gitcode_token")
    assert token == "legacy-secret"
    assert source == "legacy_rc_schema_missing"
    # 不入缓存：下一次解析重新走探测/读取（schema 修复后可恢复）
    assert tr._repo_bot_cache_get((rk, "bot_gitcode_token")) is None


def test_probe_failure_keeps_original_behavior(monkeypatch):
    """probe_ok=False（探测自身失败）→ 不拦截：照常尝试 rc 读。"""
    rk = _rk("c")
    state = _wire(monkeypatch, {"rc": "rc-secret", "legacy": ""},
                  {"ready": False, "missing": [], "probe_ok": False})
    token, source, _cred = _strategy(rk)._resolve_bot_token(rk, "bot_gitcode_token")
    assert token == "rc-secret" and source == "rc"
    assert state["rc_reads"] == 1


def test_probe_unavailable_keeps_original_behavior(monkeypatch):
    """端口未提供探测原语（旧实现/未绑定）→ 现行为零变化。"""
    rk = _rk("d")
    state = _wire(monkeypatch, {"rc": "rc-secret", "legacy": ""}, None)

    class _NoProbe(_FakeTokens):
        def get_repo_credential_meta(self, repo_key, cred_type):
            return super().get_repo_credential_meta(repo_key, cred_type)

    # ready=None 语义：_rc_schema_probe_impl 抛异常（端口未提供该符号）
    monkeypatch.setattr(tr, "_rc_schema_probe_impl",
                        lambda: (_ for _ in ()).throw(AttributeError("no such symbol")))
    token, source, _cred = _strategy(rk)._resolve_bot_token(rk, "bot_gitcode_token")
    assert token == "rc-secret" and source == "rc"
    assert state["rc_reads"] == 1


def test_ready_ok_baseline_unchanged(monkeypatch):
    rk = _rk("e")
    state = _wire(monkeypatch, {"rc": "rc-secret", "legacy": ""}, _ready_ok())
    token, source, _cred = _strategy(rk)._resolve_bot_token(rk, "bot_gitcode_token")
    assert token == "rc-secret" and source == "rc"
    assert state["legacy_reads"] == 0
