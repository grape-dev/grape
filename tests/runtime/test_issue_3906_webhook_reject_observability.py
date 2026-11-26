"""Issue #3906：webhook 陈旧 token 第二条投递的**可定位 + 可告警**。

现场（Loki 1h）：`Webhook rejected: token mismatch for repo=grape-dev/grape` 148 条，
占该仓投递 42%（24h 1,751 条）；拒绝只留一行 WARNING，没有指标、没有告警，运维只能人工翻日志；
日志也只能定位到仓库、定位不到 hook 条目。

本文件锁定五件事：
1. 拒绝日志带 `hook=`（请求头/payload 优先，缺失 `absent`）与 `managed_hook=`（平台记录 id）；
2. 脱敏口径不变（#860/#3897）：不出现 token 明文；
3. `grape_webhook_deliveries_total{provider}` / `grape_webhook_rejected_total{provider,reason}`
   在拒绝分支递增，reason 限枚举、repo 不进 label，且 reason 的 token/signature 归因由平台卡
   `webhook_verify` 决定（PR #2168 复审 Required）；
4. `deploy/alerts.yml` 的 `GrapeWebhookRejected` 与 `GrapeWebhookRejectRatioHigh` 两条规则存在，
   比率规则**必须是计数口径**（`increase`）+ 最小投递量闸门（PR #2168 复审 Required）；
5. 拒绝路径只读一次 mgmt 配置（token 与 hook id 同源）、`webhook_id` 脏值不炸验签
   （PR #2168 复审 Optional）；
6. 变基后复审收口：空 token 归 `missing_credentials`（枚举自洽）、未装 prometheus_client
   时 `install()` 降级 no-op（PR #2168 复审 Optional）。
"""
import json
import os
import threading

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.kernel import webhook_metrics as WM
from src.domains.runtime.routes import webhook as W

_REPO = "grape-dev/grape"
_EXPECTED = "expected-secret-3906"
_ACTUAL = "stale-secret-3906"
_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")


@pytest.fixture
def registry():
    """独立 registry：本用例注册的收集器只在本 reg 计数，不吃其它用例的账。"""
    from prometheus_client import CollectorRegistry

    reg = CollectorRegistry()
    WM.install(reg)
    return reg


def _sample(reg, name, labels):
    return reg.get_sample_value(name, labels) or 0.0


# =====================================================================
# 1. hook id 定位
# =====================================================================

def test_hook_id_prefers_request_header():
    assert W._webhook_hook_id({"X-GitCode-Hook-Id": "42"}) == "header:42"
    assert W._webhook_hook_id({"x-github-hook-id": "77"}) == "header:77"


def test_hook_id_payload_fallback_and_absent():
    assert W._webhook_hook_id({}, {"hook_id": 11}) == "payload:11"
    assert W._webhook_hook_id({}, {"hook": {"id": 12}}) == "payload:12"
    assert W._webhook_hook_id({}, {}) == "absent"
    assert W._webhook_hook_id(None, None) == "absent"


def test_hook_id_strips_control_chars():
    """payload 是外部可构造的：换行/控制字符不得进 Loki 行（防日志注入）。"""
    assert W._webhook_hook_id({}, {"hook_id": "12\n34\x00"}) == "payload:1234"
    assert W._webhook_hook_id({"X-Hook-Id": "7\r\nfake=1"}) == "header:7fake=1"


def test_header_get_is_case_insensitive_on_plain_dict():
    # 历史调用方传的是混合大小写 dict（POST /api/events 内部重放）
    assert W._header_get({"X-Gitcode-Event": "issue_opened"}, "x-gitcode-event") == "issue_opened"


# =====================================================================
# 2. 拒绝日志字段 + 指标递增
# =====================================================================

def test_gitcode_token_mismatch_logs_hook_and_metrics(monkeypatch, caplog, registry):
    monkeypatch.setattr(W, "_webhook_config",
                        lambda repo, provider: {"webhook_token": _EXPECTED, "webhook_id": 123456})
    monkeypatch.setattr(W, "run_pipeline", lambda *a, **k: pytest.fail("must not dispatch"))
    caplog.set_level("WARNING")

    body = json.dumps({"project": {"path_with_namespace": _REPO}}).encode()
    r = TestClient(app).post("/webhook/gitcode", content=body,
                             headers={"X-GitCode-Token": _ACTUAL})

    assert r.status_code == 403
    text = caplog.text
    assert "hook=absent" in text
    assert "managed_hook=123456" in text
    # 脱敏口径不变：只有指纹，没有明文
    assert W._token_fingerprint(_ACTUAL) in text
    assert _EXPECTED not in text and _ACTUAL not in text

    assert _sample(registry, "grape_webhook_deliveries_total",
                   {"provider": "gitcode"}) >= 1.0
    assert _sample(registry, "grape_webhook_rejected_total",
                   {"provider": "gitcode", "reason": "token_mismatch"}) >= 1.0


def test_token_mismatch_reads_mgmt_config_once(monkeypatch, caplog):
    """拒绝路径一次读拿 token + hook id（此前两次 GSB + `SELECT *`，复审 Optional）。"""
    calls = []

    class _Svc:
        def get_repo_webhook_config(self, key):
            calls.append(key)
            return {"webhook_token": _EXPECTED, "webhook_id": 4242}

    import src.kernel.gsb.provider as gsb
    monkeypatch.setattr(gsb, "get_service", lambda _name: _Svc())
    monkeypatch.setattr(W, "run_pipeline", lambda *a, **k: pytest.fail("must not dispatch"))
    caplog.set_level("WARNING")

    body = json.dumps({"project": {"path_with_namespace": _REPO}}).encode()
    r = TestClient(app).post("/webhook/gitcode", content=body,
                             headers={"X-GitCode-Token": _ACTUAL})

    assert r.status_code == 403
    assert calls == [f"gitcode:{_REPO}"]
    assert "managed_hook=4242" in caplog.text


def test_gitcode_unmanaged_reject_is_counted(monkeypatch, registry):
    monkeypatch.setattr(W, "_webhook_config", lambda repo, provider: {})
    body = json.dumps({"project": {"path_with_namespace": _REPO}}).encode()
    r = TestClient(app).post("/webhook/gitcode", content=body)

    assert r.status_code == 404
    assert _sample(registry, "grape_webhook_rejected_total",
                   {"provider": "gitcode", "reason": "unmanaged"}) >= 1.0


# =====================================================================
# 3. 指标口径（枚举 / 幂等 / 无明文 label）
# =====================================================================

def test_reject_reason_folds_to_enum(registry):
    WM.record_reject("gitcode", "stale-token-for-repo-grape-dev/grape")
    assert _sample(registry, "grape_webhook_rejected_total",
                   {"provider": "gitcode", "reason": "other"}) >= 1.0
    # 自由文本不得成为 label（基数防线）
    assert registry.get_sample_value(
        "grape_webhook_rejected_total",
        {"provider": "gitcode", "reason": "stale-token-for-repo-grape-dev/grape"}) is None


def test_delivery_and_reject_share_provider_label(registry):
    WM.record_delivery("gitcode")
    WM.record_reject("gitcode", "token_mismatch")
    WM.record_reject("gitcode", "token_mismatch")
    assert _sample(registry, "grape_webhook_deliveries_total",
                   {"provider": "gitcode"}) >= 1.0
    assert _sample(registry, "grape_webhook_rejected_total",
                   {"provider": "gitcode", "reason": "token_mismatch"}) >= 2.0


def test_install_is_idempotent_per_registry(registry):
    from prometheus_client import CollectorRegistry

    assert WM.install(registry) is False          # 同一 registry 不重复注册
    assert WM.install(CollectorRegistry()) is True  # 新 registry 可注册


def test_record_is_noop_before_install():
    """清空后 record 是 no-op；结束后**原样恢复**快照（不新建 registry，复审 Optional）。

    新建 registry 会让 insight 的 registry 指针在进程内丢失，跨文件用例互相污染。
    """
    snapshot = list(WM._INSTALLS)
    WM.reset_installs()
    try:
        assert WM._INSTALLS == []
        WM.record_delivery("gitcode")            # 未安装：no-op，绝不抛
        WM.record_reject("gitcode", "token_mismatch")
    finally:
        WM._INSTALLS[:] = snapshot
    assert WM._INSTALLS == snapshot


def test_reason_enum_contract():
    assert WM.REJECT_REASONS == ("token_mismatch", "signature_mismatch",
                                 "missing_credentials", "unmanaged", "other")


# =====================================================================
# 3b. reason 归因由平台卡 webhook_verify 决定（复审 Required 3）
# =====================================================================

def test_verify_reject_reason_follows_card_webhook_verify():
    # Gitee 卡 = token_compare（明文密码比对）：陈旧密码必须落 token_mismatch
    assert W._verify_reject_reason(
        "gitee", "signature mismatch", {"x-gitee-token": _ACTUAL}) == "token_mismatch"
    assert W._verify_reject_reason(
        "gitee", "signature mismatch", {"x-gitee-signature": _ACTUAL}) == "token_mismatch"
    # Gitee 真 HMAC 头（X-Hub-Signature-256）失败仍是签名问题，不能记成 token
    assert W._verify_reject_reason(
        "gitee", "signature mismatch", {"x-hub-signature-256": "sha256=dead"}) == "signature_mismatch"
    # hmac 卡（gitcode/github 内置）保持 signature_mismatch
    assert W._verify_reject_reason(
        "gitcode", "signature mismatch", {"x-hub-signature-256": "sha256=dead"}) == "signature_mismatch"
    # 凭据缺失优先（HTTP 401 语义，与状态码分支同判据）
    assert W._verify_reject_reason("gitee", "missing signature", {}) == "missing_credentials"


def test_gitee_token_compare_reject_is_token_mismatch(monkeypatch, registry):
    """端到端：/webhook/gitee 陈旧 token → `{provider="gitee",reason="token_mismatch"}`。"""
    monkeypatch.setattr(W, "_webhook_config",
                        lambda repo, provider: {"webhook_token": _EXPECTED, "webhook_id": 9})
    body = json.dumps({"repository": {"full_name": _REPO}}).encode()
    r = TestClient(app).post("/webhook/gitee", content=body,
                             headers={"X-Gitee-Token": _ACTUAL})

    assert r.status_code == 403
    assert _sample(registry, "grape_webhook_rejected_total",
                   {"provider": "gitee", "reason": "token_mismatch"}) >= 1.0
    assert registry.get_sample_value(
        "grape_webhook_rejected_total",
        {"provider": "gitee", "reason": "signature_mismatch"}) is None


# =====================================================================
# 4. 告警规则落库 + 口径
# =====================================================================

def _alerts_text():
    with open(os.path.join(_ROOT, "deploy", "alerts.yml"), "r", encoding="utf-8") as f:
        return f.read()


def test_alerts_rules_exist():
    text = _alerts_text()
    assert "alert: GrapeWebhookRejected" in text
    assert "alert: GrapeWebhookRejectRatioHigh" in text
    assert "grape_webhook_rejected_total" in text
    assert "grape_webhook_deliveries_total" in text


def test_ratio_rule_uses_counts_not_rates():
    """比率规则必须是计数口径 + 最小投递量闸门（复审 Required 1）。

    旧写法 `rate()` + `clamp_min(…, 1)` 的下限是「每秒 1 次投递」（3,600/h），
    现场 353 投递/h + 148 拒绝/h 被稀释成 4.1% < 5%，规则永不触发。
    """
    text = _alerts_text()
    ratio_block = text.split("alert: GrapeWebhookRejectRatioHigh", 1)[1].split("- alert:", 1)[0]
    assert "for: 15m" in ratio_block
    assert "increase(grape_webhook_rejected_total[15m])" in ratio_block
    assert "increase(grape_webhook_deliveries_total[15m])" in ratio_block
    assert "rate(" not in ratio_block                    # 速率口径 = 单位错配回归
    assert ">= 10" in ratio_block                        # 低样本仓闸门
    assert ">0.05" in ratio_block.replace(" ", "")


def test_ratio_rule_math_on_field_traffic():
    """现场数据代入：计数口径命中、旧的速率+clamp_min 口径不命中。"""
    rejected_15m, deliveries_15m = 37, 88        # 148/h、353/h 折算 15 分钟
    assert rejected_15m / max(deliveries_15m, 1) > 0.05          # increase 口径 → 42%
    assert deliveries_15m >= 10                                   # 过最小量闸门
    # 旧口径：rate = 条数/900s；分母被 clamp_min 抬到 1 次/秒
    old = (rejected_15m / 900) / max(deliveries_15m / 900, 1)
    assert old < 0.05                                            # 4.1%：永不触发


# =====================================================================
# 5. mgmt 契约：webhook_id 脏值不炸验签读路径（复审 Optional）
# =====================================================================

def test_webhook_id_dirty_column_does_not_break_auth_read(monkeypatch):
    from src.domains.contracts.local import mgmt_local as ML

    class _Cur:
        description = [("webhook_id",)]

        def execute(self, *a, **k):
            pass

        def fetchone(self):
            return ("not-a-number",)

    class _Db:
        def cursor(self):
            return _Cur()

    monkeypatch.setattr(ML.MgmtServiceLocal, "_db", property(lambda self: _Db()))
    monkeypatch.setattr(ML.MgmtServiceLocal, "_lock", property(lambda self: threading.Lock()))
    monkeypatch.setattr(ML, "_repo_credential", lambda repo_key, cred_type: "")
    monkeypatch.setattr(
        ML.MgmtServiceLocal, "_managed_repo_row",
        lambda self, c, repo_key: {"repo_key": repo_key, "webhook_id": "not-a-number",
                                   "gitcode_webhook_token": _EXPECTED})

    svc = ML.MgmtServiceLocal.__new__(ML.MgmtServiceLocal)
    cfg = svc.get_repo_webhook_config(f"gitcode:{_REPO}")

    # 脏值落 0（绝不能抛：抛了 `_webhook_config` 归空 → 该仓投递全变 unmanaged 404）
    assert cfg["webhook_id"] == 0
    assert cfg["webhook_token"] == _EXPECTED
    assert W._hook_id_label(cfg) == "absent"
    assert W._hook_id_label({"webhook_id": 77}) == "77"


# =====================================================================
# 6. 复审第二轮（PR #2168 变基后）：枚举自洽 + 依赖缺失不炸启动
# =====================================================================

def test_gitcode_missing_token_counts_missing_credentials(monkeypatch, registry):
    """完全没带 token 必须记 `missing_credentials`，而不是 `token_mismatch`（复审 Optional）。

    两者处置相反：token_mismatch = 平台 Secret 与 Grape 配置不一致（删陈旧 hook / 统一
    Secret）；missing_credentials = 平台侧根本没配 Secret（去平台补一条）。混记会把值班
    派到错误方向；日志侧 `reason=absent` 与指标枚举必须同口径。
    """
    monkeypatch.setattr(W, "_webhook_config",
                        lambda repo, provider: {"webhook_token": _EXPECTED})

    body = json.dumps({"project": {"path_with_namespace": _REPO}}).encode()
    r = TestClient(app).post("/webhook/gitcode", content=body)   # 无 X-Gitcode-Token

    assert r.status_code == 403
    assert _sample(registry, "grape_webhook_rejected_total",
                   {"provider": "gitcode", "reason": "missing_credentials"}) >= 1.0
    assert registry.get_sample_value(
        "grape_webhook_rejected_total",
        {"provider": "gitcode", "reason": "token_mismatch"}) is None


def test_install_degrades_to_noop_without_prometheus_client(monkeypatch):
    """不带 prometheus_client 的进程 import observability 不得启动即抛（复审 Optional）。

    `observability/__init__.py` 顶层就调 `install()`：此前只捕 ValueError，`ImportError`
    会一路冒到进程启动（ModuleNotFoundError）——worker 包/精简镜像直接起不来。
    """
    import sys
    from prometheus_client import CollectorRegistry

    snapshot = list(WM._INSTALLS)
    monkeypatch.setitem(sys.modules, "prometheus_client", None)   # import → ImportError
    try:
        assert WM.install(CollectorRegistry()) is False
        assert WM._INSTALLS == snapshot                           # 不落半成品收集器
        WM.record_delivery("gitcode")                             # 仍是 no-op，不抛
    finally:
        WM._INSTALLS[:] = snapshot
