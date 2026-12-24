"""C2：系统 LLM 凭据健康检查的外部调用结构化日志。

钉死四条（架构守卫 C2：外部调用必须留可排障日志）：
1. 成功 → ``log.info``，字段 provider/host/status_code/latency_ms/ok=true；
2. 平台返回非 2xx → ``log.warning``，ok=false + error=http_status；
3. 网络/超时异常 → ``log.warning``，ok=false + error=<异常类名>，status_code=0；
4. 凭据不全 → ``log.warning``（error=incomplete_credentials）且不发起外部请求；
   任何一条日志都不得出现 api_key（含前缀）。
"""
import logging

import pytest

_CRED_ID = "c2-health-log-cred"
_ENGINE = "c2-health-log"


@pytest.fixture(scope="module", autouse=True)
def _system_llm_table():
    """走生产同一条 owner 建表路径（沙箱配置面 6 表，含 system_llm_credentials）。

    该表不属注册式迁移，只在 mgmt 启动时由 ``ensure_sandbox_config_tables`` 建；
    单测直接调用它（seed=False，不写官方域名）。
    """
    from src.domains.mgmt.sandbox_schema import ensure_sandbox_config_tables
    ensure_sandbox_config_tables(seed=False)


def _seed_cred(provider="openai", base_url="https://api.example.test/v1",
               model="gpt-test", key_enc="enc:sk-secret"):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_system_llm_credentials WHERE id=? OR engine_type=?",
                  (_CRED_ID, _ENGINE))
        c.execute("INSERT INTO grape_t_system_llm_credentials "
                  "(id, engine_type, provider, api_key_enc, base_url, model) "
                  "VALUES (?,?,?,?,?,?)",
                  (_CRED_ID, _ENGINE, provider, key_enc, base_url, model))
        db.commit()


def _cleanup():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_system_llm_credentials WHERE id=? OR engine_type=?",
                  (_CRED_ID, _ENGINE))
        db.commit()


def _health(monkeypatch):
    import src.domains.mgmt.admin.system_llm_routes as mod
    # 只验证日志与返回，不做真实加解密。
    monkeypatch.setattr("src.kernel.crypto.decrypt",
                        lambda v: str(v or "").removeprefix("enc:"))
    return mod.health_check_system_llm(_CRED_ID, admin={"id": 1, "username": "tester"})


def _system_llm_msgs(caplog):
    return [r.getMessage() for r in caplog.records if "[system-llm]" in r.getMessage()]


def test_success_logs_structured_info(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    _seed_cred()
    try:
        class _Resp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        monkeypatch.setattr("src.domains.mgmt.llm_endpoint_guard.safe_llm_request",
                            lambda req, timeout=None: _Resp())
        out = _health(monkeypatch)
        assert out == {"ok": True, "status_code": 200, "message": "连接成功"}

        msgs = _system_llm_msgs(caplog)
        ok_msgs = [m for m in msgs if "health-check ok" in m]
        assert len(ok_msgs) == 1, f"成功路径必须且只打一条 ok 日志，实际: {msgs}"
        msg = ok_msgs[0]
        for frag in ("cred=" + _CRED_ID, "provider=openai", "host=api.example.test",
                     "status_code=200", "ok=true", "latency_ms="):
            assert frag in msg, f"日志缺字段 {frag}: {msg}"
        levels = [r.levelno for r in caplog.records if "health-check ok" in r.getMessage()]
        assert levels == [logging.INFO]
        assert "sk-secret" not in " ".join(msgs), "api_key 不得入日志"
    finally:
        _cleanup()


def test_non_2xx_logs_warning(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    _seed_cred()
    try:
        class _Resp:
            status = 502

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        monkeypatch.setattr("src.domains.mgmt.llm_endpoint_guard.safe_llm_request",
                            lambda req, timeout=None: _Resp())
        out = _health(monkeypatch)
        assert out == {"ok": False, "status_code": 502, "message": "平台返回异常"}

        warns = [r for r in caplog.records if "health-check failed" in r.getMessage()]
        assert len(warns) == 1 and warns[0].levelno == logging.WARNING
        msg = warns[0].getMessage()
        for frag in ("status_code=502", "ok=false", "error=http_status", "latency_ms="):
            assert frag in msg, f"失败日志缺字段 {frag}: {msg}"
    finally:
        _cleanup()


def test_network_exception_logs_warning(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    _seed_cred()
    try:
        def _boom(req, timeout=None):
            raise TimeoutError("timed out")

        monkeypatch.setattr("src.domains.mgmt.llm_endpoint_guard.safe_llm_request", _boom)
        out = _health(monkeypatch)
        assert out["ok"] is False and out["status_code"] == 0
        assert out["message"] == "连接失败：TimeoutError"

        warns = [r for r in caplog.records if "health-check failed" in r.getMessage()]
        assert len(warns) == 1 and warns[0].levelno == logging.WARNING
        msg = warns[0].getMessage()
        for frag in ("status_code=0", "ok=false", "error=TimeoutError", "latency_ms="):
            assert frag in msg, f"异常日志缺字段 {frag}: {msg}"
        assert "timed out" not in msg, "只记异常类型，不把底层文本塞进日志消息"
    finally:
        _cleanup()


def test_incomplete_credentials_warns_without_external_call(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    _seed_cred(model="")
    calls = []

    def _no_call(*a, **k):
        calls.append(1)

    monkeypatch.setattr("src.domains.mgmt.llm_endpoint_guard.safe_llm_request", _no_call)
    try:
        out = _health(monkeypatch)
        assert out["ok"] is False and "不完整" in out["message"]
        assert calls == [], "凭据不全时不得发起外部请求"
        warns = [r for r in caplog.records if "health-check skipped" in r.getMessage()]
        assert len(warns) == 1 and warns[0].levelno == logging.WARNING
        msg = warns[0].getMessage()
        for frag in ("ok=false", "error=incomplete_credentials", "missing=model"):
            assert frag in msg, f"skip 日志缺字段 {frag}: {msg}"
    finally:
        _cleanup()


def test_plain_http_endpoint_rejected_before_request(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    _seed_cred(base_url="http://api.example.test/v1")
    calls = []

    def _no_call(*a, **k):
        calls.append(1)

    monkeypatch.setattr("src.domains.mgmt.llm_endpoint_guard.safe_llm_request", _no_call)
    try:
        out = _health(monkeypatch)
        assert out["ok"] is False and out["status_code"] == 0
        assert out["error_code"] == "endpoint_scheme_not_allowed"
        assert calls == [], "危险 endpoint 不得发起外部请求"
        warns = [r for r in caplog.records if "health-check blocked" in r.getMessage()]
        assert len(warns) == 1
        msg = warns[0].getMessage()
        for frag in ("error=endpoint_rejected", "code=endpoint_scheme_not_allowed"):
            assert frag in msg, f"拒绝日志缺字段 {frag}: {msg}"
        assert "sk-secret" not in " ".join(_system_llm_msgs(caplog))
    finally:
        _cleanup()


def test_invalid_scheme_endpoint_rejected_before_request(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    _seed_cred(base_url="ftp://api.example.test/v1")
    calls = []

    def _no_call(*a, **k):
        calls.append(1)

    monkeypatch.setattr("src.domains.mgmt.llm_endpoint_guard.safe_llm_request", _no_call)
    try:
        out = _health(monkeypatch)
        assert out["ok"] is False and out["status_code"] == 0
        assert out["error_code"] == "endpoint_scheme_not_allowed"
        assert calls == [], "非法 scheme 不得发起外部请求"
        warns = [r for r in caplog.records if "health-check blocked" in r.getMessage()]
        assert len(warns) == 1
        msg = warns[0].getMessage()
        for frag in ("error=endpoint_rejected", "code=endpoint_scheme_not_allowed"):
            assert frag in msg, f"拒绝日志缺字段 {frag}: {msg}"
        assert "sk-secret" not in " ".join(_system_llm_msgs(caplog))
    finally:
        _cleanup()


@pytest.mark.parametrize("base_url", [
    "https://169.254.169.254/latest/meta-data",
    "https://198.51.100.10/v1",
])
def test_private_ip_endpoint_rejected_before_request(monkeypatch, base_url):
    _seed_cred(base_url=base_url)
    calls = []

    def _no_call(*a, **k):
        calls.append(1)

    monkeypatch.setattr("src.domains.mgmt.llm_endpoint_guard.safe_llm_request", _no_call)
    try:
        out = _health(monkeypatch)
        assert out["ok"] is False
        assert out["error_code"] == "endpoint_private_network"
        assert calls == []
    finally:
        _cleanup()


def test_redirect_rejection_surfaces_error_code(monkeypatch):
    _seed_cred()
    from src.domains.mgmt.llm_endpoint_guard import EndpointGuardError

    def _redirect(req, timeout=None):
        raise EndpointGuardError("endpoint_redirect_blocked", "endpoint redirect rejected")

    monkeypatch.setattr("src.domains.mgmt.llm_endpoint_guard.safe_llm_request", _redirect)
    try:
        out = _health(monkeypatch)
        assert out["ok"] is False and out["status_code"] == 0
        assert out["error_code"] == "endpoint_redirect_blocked"
        assert out["message"] == "连接失败：endpoint redirect rejected"
    finally:
        _cleanup()