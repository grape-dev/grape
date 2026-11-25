"""Issue #3906：webhook 陈旧 token 第二条投递的**可定位 + 可告警**。

现场（Loki 1h）：`Webhook rejected: token mismatch for repo=grape-dev/grape` 148 条，
占该仓投递 42%（24h 1,751 条）；拒绝只留一行 WARNING，没有指标、没有告警，运维只能人工翻日志；
日志也只能定位到仓库、定位不到 hook 条目。

本文件锁定四件事：
1. 拒绝日志带 `hook=`（请求头/payload 优先，缺失 `absent`）与 `managed_hook=`（平台记录 id）；
2. 脱敏口径不变（#860/#3897）：不出现 token 明文；
3. `grape_webhook_deliveries_total{provider}` / `grape_webhook_rejected_total{provider,reason}`
   在拒绝分支递增，reason 限枚举、repo 不进 label；
4. `deploy/alerts.yml` 含 `GrapeWebhookTokenMismatch` 与 `GrapeWebhookRejectRatioHigh` 两条规则。
"""
import json
import os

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


def test_header_get_is_case_insensitive_on_plain_dict():
    # 历史调用方传的是混合大小写 dict（POST /api/events 内部重放）
    assert W._header_get({"X-Gitcode-Event": "issue_opened"}, "x-gitcode-event") == "issue_opened"


# =====================================================================
# 2. 拒绝日志字段 + 指标递增
# =====================================================================

def test_gitcode_token_mismatch_logs_hook_and_metrics(monkeypatch, caplog, registry):
    monkeypatch.setattr(W, "_expected_webhook_token", lambda repo, provider: _EXPECTED)
    monkeypatch.setattr(W, "_managed_hook_id", lambda repo, provider: "123456")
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

    assert (registry.get_sample_value("grape_webhook_deliveries_total",
                                     {"provider": "gitcode"}) or 0.0) >= 1.0
    assert (registry.get_sample_value("grape_webhook_rejected_total",
                                     {"provider": "gitcode", "reason": "token_mismatch"}) or 0.0) >= 1.0


def test_gitcode_unmanaged_reject_is_counted(monkeypatch, registry):
    monkeypatch.setattr(W, "_expected_webhook_token", lambda repo, provider: "")
    body = json.dumps({"project": {"path_with_namespace": _REPO}}).encode()
    r = TestClient(app).post("/webhook/gitcode", content=body)

    assert r.status_code == 404
    assert (registry.get_sample_value("grape_webhook_rejected_total",
                                     {"provider": "gitcode", "reason": "unmanaged"}) or 0.0) >= 1.0


# =====================================================================
# 3. 指标口径（枚举 / 幂等 / 无明文 label）
# =====================================================================

def test_reject_reason_folds_to_enum(registry):
    WM.record_reject("gitcode", "stale-token-for-repo-grape-dev/grape")
    assert (registry.get_sample_value("grape_webhook_rejected_total",
                                     {"provider": "gitcode", "reason": "other"}) or 0.0) >= 1.0
    # 自由文本不得成为 label（基数防线）
    assert registry.get_sample_value(
        "grape_webhook_rejected_total",
        {"provider": "gitcode", "reason": "stale-token-for-repo-grape-dev/grape"}) is None


def test_delivery_and_reject_share_provider_label(registry):
    WM.record_delivery("gitcode")
    WM.record_reject("gitcode", "token_mismatch")
    WM.record_reject("gitcode", "token_mismatch")
    assert (registry.get_sample_value("grape_webhook_deliveries_total",
                                     {"provider": "gitcode"}) or 0.0) >= 1.0
    assert (registry.get_sample_value("grape_webhook_rejected_total",
                                     {"provider": "gitcode", "reason": "token_mismatch"}) or 0.0) >= 2.0


def test_install_is_idempotent_per_registry(registry):
    from prometheus_client import CollectorRegistry

    assert WM.install(registry) is False          # 同一 registry 不重复注册
    assert WM.install(CollectorRegistry()) is True  # 新 registry 可注册


def test_record_is_noop_before_install():
    WM.reset_installs()
    try:
        WM.record_delivery("gitcode")            # 未安装：no-op，绝不抛
        WM.record_reject("gitcode", "token_mismatch")
    finally:
        from prometheus_client import CollectorRegistry

        WM.install(CollectorRegistry())


def test_reason_enum_contract():
    assert WM.REJECT_REASONS == ("token_mismatch", "signature_mismatch",
                                 "missing_credentials", "unmanaged", "other")


# =====================================================================
# 4. 告警规则落库
# =====================================================================

def test_alerts_rules_exist():
    with open(os.path.join(_ROOT, "deploy", "alerts.yml"), "r", encoding="utf-8") as f:
        text = f.read()
    assert "alert: GrapeWebhookTokenMismatch" in text
    assert "alert: GrapeWebhookRejectRatioHigh" in text
    assert "grape_webhook_rejected_total" in text
    assert "grape_webhook_deliveries_total" in text
    # 比率规则必须带窗口算子去抖，否则低投递量下误报
    ratio_block = text.split("alert: GrapeWebhookRejectRatioHigh", 1)[1].split("- alert:", 1)[0]
    assert "for: 15m" in ratio_block
    assert ">0.05" in ratio_block.replace(" ", "")