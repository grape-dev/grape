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
    from prometheus_client import CollectorRegistry

    reg = CollectorRegistry()
    WM.install(reg)
    return reg


def _sample(reg, name, labels):
    return reg.get_sample_value(name, labels) or 0.0



def test_hook_id_prefers_request_header():
    assert W._webhook_hook_id({"X-GitCode-Hook-Id": "42"}) == "header:42"
    assert W._webhook_hook_id({"x-github-hook-id": "77"}) == "header:77"


def test_hook_id_payload_fallback_and_absent():
    assert W._webhook_hook_id({}, {"hook_id": 11}) == "payload:11"
    assert W._webhook_hook_id({}, {"hook": {"id": 12}}) == "payload:12"
    assert W._webhook_hook_id({}, {}) == "absent"
    assert W._webhook_hook_id(None, None) == "absent"


def test_hook_id_strips_control_chars():
    assert W._webhook_hook_id({}, {"hook_id": "12\n34\x00"}) == "payload:1234"
    assert W._webhook_hook_id({"X-Hook-Id": "7\r\nfake=1"}) == "header:7fake=1"


def test_header_get_is_case_insensitive_on_plain_dict():
    assert W._header_get({"X-Gitcode-Event": "issue_opened"}, "x-gitcode-event") == "issue_opened"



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
    assert W._token_fingerprint(_ACTUAL) in text
    assert _EXPECTED not in text and _ACTUAL not in text

    assert _sample(registry, "grape_webhook_deliveries_total",
                   {"provider": "gitcode"}) >= 1.0
    assert _sample(registry, "grape_webhook_rejected_total",
                   {"provider": "gitcode", "reason": "token_mismatch"}) >= 1.0


def test_token_mismatch_reads_mgmt_config_once(monkeypatch, caplog):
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



def test_reject_reason_folds_to_enum(registry):
    WM.record_reject("gitcode", "stale-token-for-repo-grape-dev/grape")
    assert _sample(registry, "grape_webhook_rejected_total",
                   {"provider": "gitcode", "reason": "other"}) >= 1.0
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

    assert WM.install(registry) is False
    assert WM.install(CollectorRegistry()) is True


def test_record_is_noop_before_install():
    snapshot = list(WM._INSTALLS)
    WM.reset_installs()
    try:
        assert WM._INSTALLS == []
        WM.record_delivery("gitcode")
        WM.record_reject("gitcode", "token_mismatch")
    finally:
        WM._INSTALLS[:] = snapshot
    assert WM._INSTALLS == snapshot


def test_reason_enum_contract():
    assert WM.REJECT_REASONS == ("token_mismatch", "signature_mismatch",
                                 "missing_credentials", "unmanaged", "other")



def test_verify_reject_reason_follows_card_webhook_verify():
    assert W._verify_reject_reason(
        "gitee", "signature mismatch", {"x-gitee-token": _ACTUAL}) == "token_mismatch"
    assert W._verify_reject_reason(
        "gitee", "signature mismatch", {"x-gitee-signature": _ACTUAL}) == "token_mismatch"
    assert W._verify_reject_reason(
        "gitee", "signature mismatch", {"x-hub-signature-256": "sha256=dead"}) == "signature_mismatch"
    assert W._verify_reject_reason(
        "gitcode", "signature mismatch", {"x-hub-signature-256": "sha256=dead"}) == "signature_mismatch"
    assert W._verify_reject_reason("gitee", "missing signature", {}) == "missing_credentials"


def test_gitee_token_compare_reject_is_token_mismatch(monkeypatch, registry):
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
    text = _alerts_text()
    ratio_block = text.split("alert: GrapeWebhookRejectRatioHigh", 1)[1].split("- alert:", 1)[0]
    assert "for: 15m" in ratio_block
    assert "increase(grape_webhook_rejected_total[15m])" in ratio_block
    assert "increase(grape_webhook_deliveries_total[15m])" in ratio_block
    assert "rate(" not in ratio_block
    assert ">= 10" in ratio_block
    assert ">0.05" in ratio_block.replace(" ", "")


def test_ratio_rule_math_on_field_traffic():
    rejected_15m, deliveries_15m = 37, 88
    assert rejected_15m / max(deliveries_15m, 1) > 0.05
    assert deliveries_15m >= 10
    old = (rejected_15m / 900) / max(deliveries_15m / 900, 1)
    assert old < 0.05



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

    assert cfg["webhook_id"] == 0
    assert cfg["webhook_token"] == _EXPECTED
    assert W._hook_id_label(cfg) == "absent"
    assert W._hook_id_label({"webhook_id": 77}) == "77"



def test_gitcode_missing_token_counts_missing_credentials(monkeypatch, registry):
    monkeypatch.setattr(W, "_webhook_config",
                        lambda repo, provider: {"webhook_token": _EXPECTED})

    body = json.dumps({"project": {"path_with_namespace": _REPO}}).encode()
    r = TestClient(app).post("/webhook/gitcode", content=body)

    assert r.status_code == 403
    assert _sample(registry, "grape_webhook_rejected_total",
                   {"provider": "gitcode", "reason": "missing_credentials"}) >= 1.0
    assert registry.get_sample_value(
        "grape_webhook_rejected_total",
        {"provider": "gitcode", "reason": "token_mismatch"}) is None


def test_install_degrades_to_noop_without_prometheus_client(monkeypatch):
    import sys
    from prometheus_client import CollectorRegistry

    snapshot = list(WM._INSTALLS)
    monkeypatch.setitem(sys.modules, "prometheus_client", None)
    try:
        assert WM.install(CollectorRegistry()) is False
        assert WM._INSTALLS == snapshot
        WM.record_delivery("gitcode")
    finally:
        WM._INSTALLS[:] = snapshot
