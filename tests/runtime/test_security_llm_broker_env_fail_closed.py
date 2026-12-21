"""安全回归：broker 换票失败不泄真实 key、claim 快照失败显式失败、LLM 票据密钥生产校验。

覆盖：
1. 生产判据 + broker=on + 缺 GRAPE_LLM_TOKEN_SECRET：/env 换票失败时响应里没有真实
   `_LLM_API_KEY`，且保留 llm_cred_missing/env_error（broker=off 直连路径不受影响）；
2. GRAPE_LLM_TOKEN_SECRET 生产判据下拒绝短值/复用 JWT_SECRET，开发/测试短值仍可用；
2b. LLM broker 票据密钥 config 轮换池（tkh1 五段格式不变）：config 优先于 env、env
   回退、零停机轮换（旧票仍验/移除旧 key 失效）、缺/错 kid_current 报错、生产弱/复用
   config 拒绝、开发短值兼容、ctrl 票 try-all 轮换验签；
2c. 密钥解析热路径缓存：同配置多次签发/验签/ctrl 往返只解析校验一次；池/kid/env
   JWT_SECRET/jwt.secret_keys 变化自动失效；弱值/复用结果不缓存；返回值副本隔离；
3. llm_proxy external 的 _token_secret RuntimeError 与 ctrl 票验签映射为 503（非 500）；
4. claim 出口 env_extra_error：agent 显式返回 `_error` 而不把空快照当成功；
5. broker 开关的布尔口径：env 标记 "0"/"false" 不得触发剥离，真值与进程
   GRAPE_LLM_BROKER=on/1/true 仍 fail-closed；
6. cloud_worker env 合并 fresh 优先：快照旧 token 不覆盖 /env 新值；
7. worker 侧 broker 标记的布尔口径：转发仅真值并归一 "1"，防御层按解析结果走
   fail-closed / direct。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import sys
import time
from contextlib import nullcontext
from unittest.mock import patch

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.agents.sandbox import token as tk  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_security_env(monkeypatch):
    """判据输入显式控制：宿主环境的 prod 标记/密钥不得改变用例口径。"""
    for name in ("GRAPE_DSN_RUNTIME", "GRAPE_DSN_MGMT", "GRAPE_DSN_INSIGHT",
                 "DEVOPS_DB_URL", "DEVOPS_DB_NAME", "GRAPE_RUNTIME_DB_NAME",
                 "DEVOPS_DB_HOST", "DEVOPS_DB_PATH", "GRAPE_HOST_ENV",
                 "GRAPE_ALLOW_DEV_ENVELOPE", "GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY",
                 "GRAPE_LLM_TOKEN_SECRET", "GRAPE_LLM_BROKER", "GRAPE_LLM_BROKER_MODE",
                 "GRAPE_LLM_BROKER_URL", "GRAPE_LLM_BROKER_CONTROL_URL",
                 "GRAPE_LLM_BROKER_DATAPLANE", "JWT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    from src.kernel import security_config as sc
    monkeypatch.setattr(sc, "_config", None)
    # 主机名带 prod 的测试机不得把所有用例误判成生产判据命中。
    import src.kernel.host_identity as hi
    monkeypatch.setattr(hi, "engine_host", lambda: "unit-host")
    tk.reset_material_cache()
    yield
    tk.reset_material_cache()


def _prod_dsn(monkeypatch):
    monkeypatch.setenv("DEVOPS_DB_NAME", "sample_prod_db")


# ─────────────────────────── 1. broker 失败不泄真实 key ───────────────────────────

class _RowCursor:
    def __init__(self, row):
        self._row = row

    def execute(self, *_a, **_k):
        return None

    def fetchone(self):
        return self._row


class _StubDB:
    """runtime_task_env 只读几行任务字段；返回固定行即可走完组装链。"""

    def __init__(self, row=(0, "", 7)):
        self._row = row

    def cursor(self):
        return _RowCursor(self._row)


def _stub_runtime_env(monkeypatch, real_key: str, extra_env: dict | None = None):
    from src.domains.runtime.routes import runtime as rt
    import src.domains.runtime.engine.service as svc
    import src.domains.runtime.pipeline.event_pipeline as ep
    import src.kernel.prompt_builder as pb

    monkeypatch.setattr(rt, "ensure_task_access", lambda *_a, **_k: None)

    def _inject(env, task_id, user_id, repo_key):
        env["_LLM_PROVIDER"] = "deepseek"
        env["_LLM_API_KEY"] = real_key
        env["_LLM_BASE_URL"] = "https://api.deepseek.com/v1"
        env["_LLM_MODEL"] = "deepseek-chat"
        return None

    _server_env = {"GRAPE_SERVER_URL": "https://g.example.com"}
    _server_env.update(extra_env or {})
    monkeypatch.setattr(rt, "_assemble_llm_credentials", _inject)
    monkeypatch.setattr(svc, "_collect_server_env",
                        lambda *_a, **_k: dict(_server_env))
    monkeypatch.setattr(svc, "sync_task_session_token", lambda _tid: "")
    monkeypatch.setattr(ep, "reconcile_task_scene_env", lambda *_a, **_k: None)
    monkeypatch.setattr(pb, "resolve_task_server_env", lambda *_a, **_k: {})


def _call_runtime_task_env(task_id: str):
    from src.domains.runtime.routes import runtime as rt
    with patch("src.kernel.session_manager.db", _StubDB()), \
         patch("src.kernel.session_manager.db_lock", nullcontext()):
        return rt.runtime_task_env(task_id, credential_id=1)


def test_prod_broker_token_issue_failure_strips_real_llm_key(monkeypatch):
    """生产缺 GRAPE_LLM_TOKEN_SECRET：换票失败后真实 key 不得随 /env 下发。"""
    import src.domains.runtime.llm_broker_settings as lbs

    real_key = "sk-REAL-BROKER-ISSUE-FAIL"
    monkeypatch.setenv("GRAPE_LLM_BROKER", "on")
    _prod_dsn(monkeypatch)
    monkeypatch.setattr(lbs, "resolve_target",
                        lambda _server_url: ("embedded", "https://g.example.com", ""))
    _stub_runtime_env(monkeypatch, real_key)

    got = _call_runtime_task_env("task-broker-issue-fail")

    env = got["env"]
    assert "_LLM_API_KEY" not in env, "换票失败时真实 key 不得留在下发 env 中"
    assert real_key not in json.dumps(got, ensure_ascii=False, default=str)
    assert got.get("llm_cred_missing") is True
    assert got.get("llm_cred_source") == "env_error"
    assert got.get("env_error") is True
    assert got.get("error_code") == "LLM_BROKER_TOKEN_ISSUE_FAILED"
    # 非敏感元数据保留，便于定位
    assert env.get("_LLM_PROVIDER") == "deepseek"
    assert env.get("_LLM_BASE_URL") == "https://api.deepseek.com/v1"


def test_broker_off_passes_direct_key_unchanged(monkeypatch):
    """broker=off 直连：真实 key 原样下发，不得被失败分支误剥离。"""
    real_key = "sk-REAL-DIRECT-MODE"
    monkeypatch.setenv("GRAPE_LLM_BROKER", "off")
    _stub_runtime_env(monkeypatch, real_key)

    got = _call_runtime_task_env("task-broker-off")

    assert got["env"].get("_LLM_API_KEY") == real_key
    assert "llm_cred_missing" not in got


@pytest.mark.parametrize("flag", ["0", "false", "False", "off", "no"])
def test_broker_env_flag_false_keeps_direct_key(monkeypatch, flag):
    """env 标记为 "0"/"false" 等假值：broker 未启用，不得按失败分支剥离真实 key。"""
    from src.domains.runtime.routes import runtime as rt

    real_key = "sk-REAL-FLAG-OFF"
    _stub_runtime_env(monkeypatch, real_key, {"GRAPE_LLM_BROKER_ENABLED": flag})
    monkeypatch.setattr(rt, "_apply_broker_token_server_side", lambda *_a, **_k: False)

    got = _call_runtime_task_env("task-broker-flag-off")

    assert got["env"].get("_LLM_API_KEY") == real_key
    assert "llm_cred_missing" not in got


@pytest.mark.parametrize("flag", ["1", "true", "True", "on", "yes", True])
def test_broker_env_flag_true_strips_real_key_on_failure(monkeypatch, flag):
    """env 标记为真值（含布尔 True）且换票未生效：仍 fail-closed 剥离真实 key。"""
    from src.domains.runtime.routes import runtime as rt

    real_key = "sk-REAL-FLAG-ON"
    _stub_runtime_env(monkeypatch, real_key, {"GRAPE_LLM_BROKER_ENABLED": flag})
    monkeypatch.setattr(rt, "_apply_broker_token_server_side", lambda *_a, **_k: False)

    got = _call_runtime_task_env("task-broker-flag-on")

    assert "_LLM_API_KEY" not in got["env"]
    assert got.get("llm_cred_missing") is True
    assert got.get("error_code") == "LLM_BROKER_TOKEN_ISSUE_FAILED"


@pytest.mark.parametrize("switch,triggers", [
    ("on", True), ("1", True), ("true", True), ("yes", False), ("off", False),
])
def test_process_broker_switch_keeps_on_1_true_semantics(monkeypatch, switch, triggers):
    """进程开关仍只认 on/1/true；env 标记缺省时按该开关决定是否剥离。"""
    from src.domains.runtime.routes import runtime as rt

    monkeypatch.setenv("GRAPE_LLM_BROKER", switch)
    real_key = "sk-REAL-SWITCH"
    _stub_runtime_env(monkeypatch, real_key)
    monkeypatch.setattr(rt, "_apply_broker_token_server_side", lambda *_a, **_k: False)

    got = _call_runtime_task_env("task-broker-switch")

    if triggers:
        assert "_LLM_API_KEY" not in got["env"]
        assert got.get("llm_cred_missing") is True
    else:
        assert got["env"].get("_LLM_API_KEY") == real_key
        assert "llm_cred_missing" not in got


# ─────────────────────────── 2. LLM 票据密钥生产校验 ───────────────────────────

def test_production_rejects_short_llm_token_secret(monkeypatch):
    from src.domains.runtime.agents.sandbox import token as tk

    _prod_dsn(monkeypatch)
    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", "short")

    with pytest.raises(RuntimeError, match="32"):
        tk._token_secret()


def test_production_rejects_llm_token_secret_equal_to_jwt_secret(monkeypatch):
    from src.domains.runtime.agents.sandbox import token as tk

    _prod_dsn(monkeypatch)
    shared = "s" * 40
    monkeypatch.setenv("JWT_SECRET", shared)
    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", shared)

    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        tk._token_secret()


def test_dev_envelope_override_does_not_allow_weak_llm_token_secret(monkeypatch):
    """GRAPE_ALLOW_DEV_ENVELOPE 只放行 dev 信封，不能放过 LLM 票据密钥强度校验。"""
    from src.domains.runtime.agents.sandbox import token as tk

    _prod_dsn(monkeypatch)
    monkeypatch.setenv("GRAPE_ALLOW_DEV_ENVELOPE", "1")
    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", "short")

    with pytest.raises(RuntimeError, match="32"):
        tk._token_secret()


def test_production_accepts_strong_independent_llm_token_secret(monkeypatch):
    from src.domains.runtime.agents.sandbox import token as tk

    _prod_dsn(monkeypatch)
    secret = "t" * 32
    monkeypatch.setenv("JWT_SECRET", "j" * 40)
    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", secret)

    assert tk._token_secret() == secret.encode()


def test_dev_short_llm_token_secret_stays_usable(monkeypatch):
    from src.domains.runtime.agents.sandbox import token as tk

    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", "short")

    assert tk._token_secret() == b"short"


# ─────────────────────────── 2b. config 轮换池（tkh1 格式不变） ───────────────────────────

def _llm_pool(monkeypatch, secret_keys: str, kid_current: str, *,
              jwt_secret_keys: str | None = None):
    """经 security.json 真实读取链配置 llm_broker 轮换池。"""
    from src.kernel import security_config as sc
    cfg = {"llm_broker": {"secret_keys": secret_keys, "kid_current": kid_current}}
    if jwt_secret_keys is not None:
        cfg["jwt"] = {"secret_keys": jwt_secret_keys}
    monkeypatch.setattr(sc, "_load", lambda: cfg)


def test_config_pool_signs_with_current_kid_and_verifies(monkeypatch):
    old, new = "o" * 40, "n" * 40
    _llm_pool(monkeypatch, f"k1:{old},k2:{new}", "k2")

    t = tk.issue_proxy_token("task-cfg-1", "hermes")
    parts = t.split(".")
    assert parts[0] == "tkh1" and len(parts) == 5, "tkh1 五段格式不变，不新增 kid 段"
    exp = int(parts[3])
    assert parts[4] == tk._sign(new.encode(), "task-cfg-1", "hermes", exp)
    assert parts[4] != tk._sign(old.encode(), "task-cfg-1", "hermes", exp)
    assert tk._token_secret() == new.encode()
    assert tk._verify_local(t) == ("task-cfg-1", "hermes")


def test_config_pool_rotation_keeps_old_ticket_until_key_removed(monkeypatch):
    old, new = "o" * 40, "n" * 40
    exp = int(time.time()) + 300
    _llm_pool(monkeypatch, f"k1:{old},k2:{new}", "k1")
    t_old = tk._build_token("task-rot", "hermes", exp)
    _llm_pool(monkeypatch, f"k1:{old},k2:{new}", "k2")
    t_new = tk._build_token("task-rot", "hermes", exp)
    assert t_old != t_new
    assert tk._verify_local(t_old) == ("task-rot", "hermes"), "切 kid_current 后旧票仍验"
    assert tk._verify_local(t_new) == ("task-rot", "hermes")
    _llm_pool(monkeypatch, f"k2:{new}", "k2")  # 旧 key 移出池
    assert tk._verify_local(t_new) == ("task-rot", "hermes")
    with pytest.raises(tk.TokenError):
        tk._verify_local(t_old)


def test_config_pool_precedes_env_but_env_old_secret_still_verifies(monkeypatch):
    cfg, env = "c" * 40, "e" * 40
    _prod_dsn(monkeypatch)
    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", env)
    _llm_pool(monkeypatch, f"cfg1:{cfg}", "cfg1")

    t = tk.issue_proxy_token("task-prio", "hermes")
    parts = t.split(".")
    exp = int(parts[3])
    assert parts[4] == tk._sign(cfg.encode(), "task-prio", "hermes", exp)
    assert parts[4] != tk._sign(env.encode(), "task-prio", "hermes", exp)
    env_ticket = (f"tkh1.{tk._b64u('task-prio')}.{tk._b64u('hermes')}.{exp}."
                  f"{tk._sign(env.encode(), 'task-prio', 'hermes', exp)}")
    assert tk._verify_local(t) == ("task-prio", "hermes")
    assert tk._verify_local(env_ticket) == ("task-prio", "hermes"), "迁移期 env 旧票仍可验"
    assert set(tk.shared_verify_secrets()) == {cfg.encode(), env.encode()}


def test_env_fallback_used_when_config_pool_absent(monkeypatch):
    env = "e" * 40
    _prod_dsn(monkeypatch)
    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", env)

    t = tk.issue_proxy_token("task-env-only", "hermes")
    parts = t.split(".")
    assert parts[4] == tk._sign(env.encode(), "task-env-only", "hermes", int(parts[3]))
    assert tk._verify_local(t) == ("task-env-only", "hermes")
    assert tk._token_secret() == env.encode()
    assert tk.shared_verify_secrets() == [env.encode()]


@pytest.mark.parametrize("kid_current", ["", "ghost"])
def test_config_pool_requires_valid_kid_current(monkeypatch, kid_current):
    _llm_pool(monkeypatch, "k1:" + "s" * 40, kid_current)
    with pytest.raises(RuntimeError, match="kid_current"):
        tk._token_secret()
    with pytest.raises(tk.TokenIssueError):
        tk.issue_proxy_token("task-bad-kid", "hermes")
    # 配置了池却缺/错 kid_current：验签同样报配置错误，不得静默回退 env
    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", "e" * 40)
    token = (f"tkh1.{tk._b64u('task-bad-kid')}.{tk._b64u('hermes')}."
             f"{int(time.time()) + 60}.sig")
    with pytest.raises(RuntimeError, match="kid_current"):
        tk._verify_local(token)


def test_config_pool_parse_error_does_not_fall_back_to_env(monkeypatch):
    _llm_pool(monkeypatch, "no-colon-secret", "k1")
    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", "e" * 40)
    with pytest.raises(RuntimeError, match="secret_keys"):
        tk._token_secret()


def test_production_rejects_short_config_pool_secret(monkeypatch):
    _prod_dsn(monkeypatch)
    _llm_pool(monkeypatch, "k1:short", "k1")
    with pytest.raises(RuntimeError, match="32"):
        tk._token_secret()
    with pytest.raises(tk.TokenIssueError):
        tk.issue_proxy_token("task-short-pool", "hermes")


def test_production_rejects_short_non_current_config_pool_secret(monkeypatch):
    _prod_dsn(monkeypatch)
    _llm_pool(monkeypatch, "old:short,new:" + "n" * 40, "new")
    with pytest.raises(RuntimeError, match="32"):
        tk._token_secret()


def test_production_rejects_config_pool_secret_equal_to_jwt_secret(monkeypatch):
    _prod_dsn(monkeypatch)
    shared = "j" * 40
    monkeypatch.setenv("JWT_SECRET", shared)
    _llm_pool(monkeypatch, f"k1:{shared}", "k1")
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        tk._token_secret()


def test_production_rejects_config_pool_secret_equal_to_jwt_pool_secret(monkeypatch):
    _prod_dsn(monkeypatch)
    shared = "p" * 40
    _llm_pool(monkeypatch, f"k1:{shared}", "k1",
              jwt_secret_keys=f"jwt1:{shared}")
    with pytest.raises(RuntimeError, match="jwt.secret_keys"):
        tk._token_secret()


def test_production_rejects_env_secret_equal_to_jwt_pool_secret(monkeypatch):
    _prod_dsn(monkeypatch)
    shared = "p" * 40
    from src.kernel import security_config as sc
    monkeypatch.setattr(sc, "_load", lambda: {"jwt": {"secret_keys": f"jwt1:{shared}"}})
    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", shared)
    with pytest.raises(RuntimeError, match="jwt.secret_keys"):
        tk._token_secret()


def test_production_rejects_weak_env_old_secret_with_config_pool(monkeypatch):
    """config 池优先签发，但生产判据下仍拒绝弱/复用的迁移期 env 旧密钥。"""
    _prod_dsn(monkeypatch)
    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", "short")
    _llm_pool(monkeypatch, "k1:" + "s" * 40, "k1")
    with pytest.raises(RuntimeError, match="32"):
        tk._token_secret()


def test_dev_short_config_pool_secret_stays_usable(monkeypatch):
    """开发/测试（无生产判据）短值保持可用：config 池与 env 同一口径。"""
    _llm_pool(monkeypatch, "k1:short", "k1")
    assert tk._token_secret() == b"short"
    t = tk.issue_proxy_token("task-dev-pool", "hermes")
    assert tk._verify_local(t) == ("task-dev-pool", "hermes")


def test_admin_secret_configured_reflects_config_pool(monkeypatch):
    from src.domains.mgmt.routes import llm_broker_admin as adm

    assert adm._secret_configured() is False
    _llm_pool(monkeypatch, "k1:" + "s" * 40, "k1")
    assert adm._secret_configured() is True


def test_admin_secret_configured_reflects_env(monkeypatch):
    from src.domains.mgmt.routes import llm_broker_admin as adm

    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", "short")
    assert adm._secret_configured() is True


# ─────────────────────────── 2c. 密钥解析热路径缓存 ───────────────────────────

def _count_parse(monkeypatch):
    """计数 security_config.parse_secret_pool 调用（票据热路径解析次数）。"""
    from src.kernel import security_config as sc
    calls = {"parse": 0}
    orig = sc.parse_secret_pool

    def _parse(raw, label):
        calls["parse"] += 1
        return orig(raw, label)

    monkeypatch.setattr(sc, "parse_secret_pool", _parse)
    return calls


def test_material_cache_avoids_reparse_and_revalidate(monkeypatch):
    old, new = "o" * 40, "n" * 40
    _llm_pool(monkeypatch, f"k1:{old},k2:{new}", "k2")
    calls = _count_parse(monkeypatch)
    validate_calls = {"n": 0}
    orig_validate = tk._validate_material_if_prod

    def _validate(entries):
        validate_calls["n"] += 1
        return orig_validate(entries)

    monkeypatch.setattr(tk, "_validate_material_if_prod", _validate)

    t1 = tk.issue_proxy_token("task-cache-1", "hermes")
    t2 = tk.issue_proxy_token("task-cache-2", "hermes")
    assert tk._verify_local(t1) == ("task-cache-1", "hermes")
    assert tk._verify_local(t2) == ("task-cache-2", "hermes")
    assert tk.shared_secret() == new.encode()
    assert tk.shared_verify_secrets() == [old.encode(), new.encode()]
    assert tk._token_secret() == new.encode()
    assert calls["parse"] == 1, "同配置多次签发/验签不得重复解析池"
    assert validate_calls["n"] == 1, "同配置多次签发/验签不得重复校验全部候选"


def test_material_cache_invalidates_on_config_or_env_change(monkeypatch):
    old, new, env = "o" * 40, "n" * 40, "e" * 40
    _llm_pool(monkeypatch, f"k1:{old}", "k1")
    calls = _count_parse(monkeypatch)

    assert tk._token_secret() == old.encode()
    assert tk._token_secret() == old.encode()
    assert calls["parse"] == 1, "第二次同输入命中缓存"

    # 1) 池/kid_current 变更
    _llm_pool(monkeypatch, f"k1:{old},k2:{new}", "k2")
    assert tk._token_secret() == new.encode()
    assert calls["parse"] == 2

    # 2) env 旧密钥变更（config 仍优先签发，但缓存 key 变化 → 重新解析校验）
    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", env)
    assert tk._token_secret() == new.encode()
    assert calls["parse"] == 3

    # 3) env JWT_SECRET 变更（复用校验输入）
    monkeypatch.setenv("JWT_SECRET", "j" * 40)
    assert tk._token_secret() == new.encode()
    assert calls["parse"] == 4

    # 4) jwt.secret_keys 变更（复用校验输入）
    _llm_pool(monkeypatch, f"k1:{old},k2:{new}", "k2",
              jwt_secret_keys="jwt1:" + "p" * 40)
    assert tk._token_secret() == new.encode()
    assert calls["parse"] == 5


def test_material_cache_strong_result_reused_across_prod_criteria(monkeypatch):
    """强且独立的安全结果与生产判据无关，判据切换后仍可命中缓存。"""
    secret = "s" * 40
    _llm_pool(monkeypatch, f"k1:{secret}", "k1")
    calls = _count_parse(monkeypatch)

    assert tk._token_secret() == secret.encode()
    _prod_dsn(monkeypatch)
    assert tk._token_secret() == secret.encode()
    assert calls["parse"] == 1


def test_material_cache_env_fallback_hits_and_invalidates_on_jwt_change(monkeypatch):
    """env 回退路径同样缓存；JWT_SECRET 变化使缓存失效并重新校验。"""
    env = "e" * 40
    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", env)
    validate_calls = {"n": 0}
    orig_validate = tk._validate_material_if_prod

    def _validate(entries):
        validate_calls["n"] += 1
        return orig_validate(entries)

    monkeypatch.setattr(tk, "_validate_material_if_prod", _validate)

    assert tk._token_secret() == env.encode()
    assert tk._token_secret() == env.encode()
    assert tk.shared_verify_secrets() == [env.encode()]
    assert validate_calls["n"] == 1
    monkeypatch.setenv("JWT_SECRET", "j" * 40)
    assert tk._token_secret() == env.encode()
    assert validate_calls["n"] == 2, "env JWT_SECRET 变化必须重新校验"


def test_material_cache_weak_result_not_cached_and_prod_rejects(monkeypatch):
    """dev 短值放行结果不缓存：同一输入随后命中生产判据必须拒绝。"""
    _llm_pool(monkeypatch, "k1:short", "k1")
    assert tk._token_secret() == b"short"
    assert tk._token_secret() == b"short", "dev 短值可用"
    _prod_dsn(monkeypatch)
    with pytest.raises(RuntimeError, match="32"):
        tk._token_secret()
    monkeypatch.delenv("DEVOPS_DB_NAME", raising=False)
    assert tk._token_secret() == b"short"


def test_material_cache_reuse_result_not_cached_and_prod_rejects(monkeypatch):
    """dev 复用 JWT_SECRET 的放行结果不缓存：生产判据下必须拒绝。"""
    shared = "j" * 40
    monkeypatch.setenv("JWT_SECRET", shared)
    _llm_pool(monkeypatch, f"k1:{shared}", "k1")
    assert tk._token_secret() == shared.encode()
    _prod_dsn(monkeypatch)
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        tk._token_secret()


def test_material_cache_returns_copies(monkeypatch):
    """缓存结果不暴露内部可变状态：改返回值不影响后续命中。"""
    old, new = "o" * 40, "n" * 40
    _llm_pool(monkeypatch, f"k1:{old},k2:{new}", "k2")

    pool, kid, env_secret = tk._resolve_material()
    assert kid == "k2" and env_secret == ""
    pool.clear()
    pool["mutated"] = "x"
    assert tk._token_secret() == new.encode()
    assert tk.shared_verify_secrets() == [old.encode(), new.encode()]

    first = tk.shared_verify_secrets()
    first.clear()
    assert tk.shared_verify_secrets() == [old.encode(), new.encode()]


def test_reset_material_cache_forces_reparse(monkeypatch):
    secret = "s" * 40
    _llm_pool(monkeypatch, f"k1:{secret}", "k1")
    calls = _count_parse(monkeypatch)

    assert tk._token_secret() == secret.encode()
    assert tk._token_secret() == secret.encode()
    assert calls["parse"] == 1
    tk.reset_material_cache()
    assert tk._token_secret() == secret.encode()
    assert calls["parse"] == 2


def test_ctrl_ticket_hot_path_uses_material_cache(monkeypatch):
    """ctrl 票签发/验签复用同一缓存：同配置多次往返只解析一次池。"""
    from src.domains.runtime.routes import llm_broker_control as ctl

    secret = "c" * 40
    _llm_pool(monkeypatch, f"k1:{secret}", "k1")
    calls = _count_parse(monkeypatch)
    ctl.reset_used_for_tests()
    for i in range(3):
        tid = f"task-ctrl-cache-{i}"
        t = ctl.issue_ctrl_ticket(tid)
        assert ctl.verify_ctrl_ticket(t, tid) == (True, "")
    assert calls["parse"] == 1
    ctl.reset_used_for_tests()


# ─────────────────────────── 3. external/ctrl 密钥异常映射 503 ───────────────────────────

def _b64u(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _auth_request(method: str, path: str, authorization: str):
    from starlette.requests import Request
    return Request({
        "type": "http", "http_version": "1.1", "method": method,
        "scheme": "http", "path": path, "raw_path": path.encode(),
        "root_path": "", "query_string": b"",
        "headers": [(b"authorization", authorization.encode())],
        "client": ("127.0.0.1", 12345), "server": ("testserver", 80),
    })


def test_external_llm_proxy_missing_secret_returns_503(monkeypatch):
    """external 数据面直接 _verify_local：生产缺 secret 应是 503 配置错误而非 500。"""
    from src.domains.runtime.routes import llm_proxy

    monkeypatch.setenv("GRAPE_LLM_BROKER_MODE", "external")
    monkeypatch.setenv("GRAPE_LLM_BROKER_DATAPLANE", "1")
    _prod_dsn(monkeypatch)
    token = f"tkh1.{_b64u('task-ext')}.{_b64u('hermes')}.{int(time.time()) + 60}.deadbeef"
    req = _auth_request("POST", "/api/llm-proxy/t1/task-ext/chat", f"Bearer {token}")

    resp = asyncio.run(llm_proxy.llm_proxy_forward("task-ext", "chat", req))

    assert resp.status_code == 503
    assert "GRAPE_LLM_TOKEN_SECRET" in json.loads(resp.body)["detail"]


def test_external_control_plane_issue_failure_maps_to_503(monkeypatch):
    """数据面签发 ctrl 票时缺 secret：返回 503 可操作错误，不穿成 500。"""
    from src.domains.runtime.routes import llm_proxy

    monkeypatch.setenv("GRAPE_LLM_BROKER_CONTROL_URL", "http://ctrl.invalid")
    _prod_dsn(monkeypatch)
    llm_proxy._CTRL_CACHE.pop("task-ctrl-issue-fail", None)

    out = asyncio.run(llm_proxy._resolve_task_llm_via_control_plane("task-ctrl-issue-fail"))

    assert out.get("status") == 503
    assert "GRAPE_LLM_TOKEN_SECRET" in out.get("error", "")


def test_ctrl_resolve_missing_secret_returns_503(monkeypatch):
    """控制面验票时缺 secret：503 配置错误（不落 500，也不与票无效 401 混淆）。"""
    from src.domains.runtime.routes import llm_broker_control as ctl

    _prod_dsn(monkeypatch)
    monkeypatch.setattr(ctl, "_audit", lambda *_a, **_k: None)
    token = f"ctr1.t_secret.{int(time.time()) + 60}.deadbeef.sig"
    req = _auth_request("GET", "/api/runtime/llm-broker/resolve", f"Bearer {token}")

    resp = ctl.ctrl_resolve("t_secret", req)

    assert resp.status_code == 503
    assert "GRAPE_LLM_TOKEN_SECRET" in json.loads(resp.body)["detail"]


def test_ctrl_ticket_rotation_verifies_all_pool_keys(monkeypatch):
    """ctrl 票同样 try-all：切换 kid_current 后旧 ctrl 票仍验，旧 key 移出池后失效。"""
    from src.domains.runtime.routes import llm_broker_control as ctl

    old, new = "o" * 40, "n" * 40
    _llm_pool(monkeypatch, f"k1:{old},k2:{new}", "k1")
    ctl.reset_used_for_tests()
    t_old = ctl.issue_ctrl_ticket("task-ctrl-rot")
    _llm_pool(monkeypatch, f"k1:{old},k2:{new}", "k2")
    t_new = ctl.issue_ctrl_ticket("task-ctrl-rot")
    assert t_old != t_new
    assert ctl.verify_ctrl_ticket(t_old, "task-ctrl-rot") == (True, "")
    ctl.reset_used_for_tests()
    assert ctl.verify_ctrl_ticket(t_new, "task-ctrl-rot") == (True, "")

    ctl.reset_used_for_tests()
    _llm_pool(monkeypatch, f"k2:{new}", "k2")  # 旧 key 移出池
    assert ctl.verify_ctrl_ticket(t_new, "task-ctrl-rot") == (True, "")
    ctl.reset_used_for_tests()
    assert ctl.verify_ctrl_ticket(t_old, "task-ctrl-rot") == (False, "invalid")
    ctl.reset_used_for_tests()


def test_ctrl_ticket_accepts_migration_env_old_secret(monkeypatch):
    """迁移期仍设置的 env 旧密钥签出的在途 ctrl 票，在 config 池下仍可验。"""
    from src.domains.runtime.routes import llm_broker_control as ctl

    new, env = "n" * 40, "e" * 40
    _prod_dsn(monkeypatch)
    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", env)
    _llm_pool(monkeypatch, f"k1:{new}", "k1")
    exp = int(time.time()) + 20
    nonce = "deadbeefdeadbeef"
    msg = f"ctrl|task-ctrl-mig|{exp}|{nonce}".encode()
    ticket = (f"ctr1.task-ctrl-mig.{exp}.{nonce}."
              f"{hmac.new(env.encode(), msg, hashlib.sha256).hexdigest()}")
    ctl.reset_used_for_tests()
    assert ctl.verify_ctrl_ticket(ticket, "task-ctrl-mig") == (True, "")
    ctl.reset_used_for_tests()


def test_ctrl_verify_config_pool_bad_kid_maps_unavailable(monkeypatch):
    """config 池缺/错 kid_current 是配置故障：verify_ctrl_ticket 报 unavailable（503）。"""
    from src.domains.runtime.routes import llm_broker_control as ctl

    _llm_pool(monkeypatch, "k1:" + "s" * 40, "ghost")
    token = f"ctr1.t_secret.{int(time.time()) + 60}.deadbeef.sig"
    assert ctl.verify_ctrl_ticket(token, "t_secret") == (False, "unavailable")
    assert ctl._http_for("unavailable") == 503


# ─────────────────────────── 4. claim env_extra_error 显式失败 ───────────────────────────

def test_agent_claim_env_extra_error_fails_explicitly(monkeypatch, tmp_path):
    """claim 出口 env_extra={} + env_extra_error：不得拿空值本地解密当成功。"""
    from src.domains.runtime.engine import agent
    from src.domains.runtime.engine import dependency_check, usage_collect
    from src.domains.runtime.engine.env_extra_security import ENV_EXTRA_KEY_UNKNOWN

    monkeypatch.setattr(usage_collect, "UsageCollector",
                        lambda *a, **k: type("UC", (), {"start": lambda s: None})())
    monkeypatch.setattr(dependency_check, "validate_task_dependencies",
                        lambda *_a, **_k: None)

    class _StubClient:
        async def get_task_env_with_extra(self, tid):
            return {}, False, {}

    (tmp_path / "cwd").mkdir()
    task = {
        "id": "t-claim-env-error", "cwd": str(tmp_path / "cwd"),
        "agent_type": "coding", "repo_key": "gitcode:owner/repo",
        "event_type": "test", "env_extra": {},
        "env_extra_error": ENV_EXTRA_KEY_UNKNOWN,
    }

    result = asyncio.run(agent._execute_task_impl(_StubClient(), task, "oc-worker"))

    assert result.get("_started") is False
    err = result.get("_error") or ""
    assert ENV_EXTRA_KEY_UNKNOWN in err
    assert "t-claim-env-error" in err


def test_cloud_worker_guard_reads_claim_env_extra_error():
    """cloud_worker 同为 claim 出口 env_extra_error 的消费方（整函数依赖过重，源级断言）。"""
    import inspect
    from src.domains.runtime.engine import cloud_worker as cw

    src = inspect.getsource(cw._cloud_execute_task)
    assert 'task.get("env_extra_error")' in src
    assert "claim:" in src
    assert "ENV_SNAPSHOT_UNAVAILABLE" in src


def test_cloud_worker_snapshot_merge_prefers_fresh_env():
    """env_extra 快照旧 token 不得覆盖 /env 刚下发的新值（与 agent.py 同一合并口径）。"""
    import inspect
    from src.domains.runtime.engine import cloud_worker as cw

    fresh = {"_LLM_API_KEY": "fresh-token", "DEVOPS_EVENT_TYPE": "issue",
             "GRAPE_LLM_BROKER_ENABLED": "1"}
    snapshot = {"_LLM_API_KEY": "stale-token", "DEVOPS_EVENT_TYPE": "old",
                "SNAPSHOT_ONLY": "keep"}
    merged = cw._merge_snapshot_env(fresh, snapshot)

    assert merged["_LLM_API_KEY"] == "fresh-token"
    assert merged["DEVOPS_EVENT_TYPE"] == "issue"
    assert merged["GRAPE_LLM_BROKER_ENABLED"] == "1"
    assert merged["SNAPSHOT_ONLY"] == "keep", "快照自有键必须保留"
    assert fresh["_LLM_API_KEY"] == "fresh-token", "合并不得回写入参"

    src = inspect.getsource(cw._cloud_execute_task)
    assert "env = _merge_snapshot_env(env, _api_snap)" in src, "/env 快照路径必须 fresh 优先"
    assert "env = _merge_snapshot_env(env, _local_env)" in src, "本地解密路径同样 fresh 优先"
    assert "env.update(_api_snap)" not in src and "env.update(_local_env)" not in src, \
        "不得保留快照覆盖新鲜值的旧合并顺序"
    assert 'task["env_extra"] = dict(_api_snap)' in src, "task['env_extra'] 仍保存快照 dict"


# ─────────────────────────── 5. worker 侧 broker 标记布尔语义 ───────────────────────────

@pytest.mark.parametrize("value,expected", [
    ("1", True), ("true", True), ("True", True), ("on", True), ("yes", True),
    (True, True), (1, True), (" 1 ", True),
    ("0", False), ("false", False), ("False", False), ("off", False), ("no", False),
    ("", False), ("  ", False), (None, False), (False, False), (0, False),
])
def test_worker_broker_flag_helper_matches_server_semantics(value, expected):
    """worker 侧 broker 标记解析与 runtime.py 同口径（布尔 True / 1 / true / on / yes）。"""
    from src.domains.runtime.engine import cloud_worker as cw
    from src.domains.runtime.routes import runtime as rt

    assert cw._broker_env_flag_on(value) is expected
    assert rt._broker_env_flag_on(value) is expected, "worker 与服务端判据必须同语义"


def test_worker_forwards_only_truthy_broker_marker():
    """task_env 标记仅真值转发且归一为 "1"；保留 task_env.get(...) 字面锚（wiring 测试依赖）。"""
    import inspect
    from src.domains.runtime.engine import cloud_worker as cw

    src = inspect.getsource(cw._cloud_execute_task)
    assert 'if _broker_env_flag_on(task_env.get("GRAPE_LLM_BROKER_ENABLED")):' in src
    assert 'env["GRAPE_LLM_BROKER_ENABLED"] = "1"' in src
    assert 'if task_env.get("GRAPE_LLM_BROKER_ENABLED"):' not in src, \
        "不得再用 truthy 判据转发（\"0\"/\"false\" 会被当开启）"
    assert 'task_env["GRAPE_LLM_BROKER_ENABLED"]' not in src, "转发值必须归一为 \"1\""


def test_worker_defense_uses_parsed_flag_and_keeps_direct_shape():
    """防御层用解析后的布尔标记；direct/proxy 日志形态与 fail-closed 结构保持。"""
    import inspect
    from src.domains.runtime.engine import cloud_worker as cw

    src = inspect.getsource(cw._cloud_execute_task)
    assert '_broker_enabled_flag = _broker_env_flag_on(env.get("GRAPE_LLM_BROKER_ENABLED"))' in src
    assert '_broker_enabled_flag = env.get("GRAPE_LLM_BROKER_ENABLED", "")' not in src, \
        "不得再用原始字符串判真（\"0\"/\"false\" 会误入 fail-closed）"
    assert "if _broker_enabled_flag:" in src
    assert "if _key_form and not _is_ticket(_key_form):" in src
    assert '"proxy" if _broker_enabled_flag else "direct"' in src


@pytest.mark.parametrize("flag,api_key,expect_fail", [
    ("1", "sk-REAL-WORKER-DEFENSE", True),
    ("true", "sk-REAL-WORKER-DEFENSE", True),
    ("on", "sk-REAL-WORKER-DEFENSE", True),
    ("yes", "sk-REAL-WORKER-DEFENSE", True),
    (True, "sk-REAL-WORKER-DEFENSE", True),
    ("0", "sk-REAL-WORKER-DEFENSE", False),
    ("false", "sk-REAL-WORKER-DEFENSE", False),
    ("off", "sk-REAL-WORKER-DEFENSE", False),
    (False, "sk-REAL-WORKER-DEFENSE", False),
    ("1", "tkh1.task.backend.999.sig", False),
    ("0", "tkh1.task.backend.999.sig", False),
])
def test_worker_defense_flag_truth_table(flag, api_key, expect_fail):
    """防御层真值表（与 _cloud_execute_task 防御分支同构）：
    "0"/"false" + 真实 key 按 direct 放行，真值 + 真实 key 才 fail-closed，票据形态不误伤。
    """
    from src.domains.runtime.agents.sandbox.token import is_ticket
    from src.domains.runtime.engine import cloud_worker as cw

    broker_on = cw._broker_env_flag_on(flag)
    assert (broker_on and bool(api_key) and not is_ticket(api_key)) is expect_fail
