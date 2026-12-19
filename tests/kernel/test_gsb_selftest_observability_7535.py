"""Issue #7535：GSB 自检失败必须进指标、告警规则与健康视图.

覆盖：
- 失败一轮 `gsb_selftest_failures_total{service,method}` 递增、连续失败轮数进 Gauge；
- 进程内快照含最近结果 / 最近成功时间 / 连续失败轮数；
- `/health` 暴露 `gsb_selftest` 且不改 liveness 200；
- `deploy/alerts.yml` 里连续失败达阈值的服务命中告警规则。
"""
from __future__ import annotations

from pathlib import Path

import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient


class _FailingSvc:
    def get_runtimes(self):
        return []

    def aggregate_runtime_stats(self):
        raise RuntimeError("remote unreachable")


def test_selftest_records_metric_and_consecutive_rounds(monkeypatch):
    from prometheus_client import CollectorRegistry, generate_latest

    from src.kernel.gsb import metrics as gsb_metrics
    from src.kernel.gsb import selftest

    gsb_metrics._CLIENT_REQUESTS = None
    gsb_metrics._CLIENT_DURATION = None
    gsb_metrics._WRITE_AMBIGUOUS = None
    gsb_metrics._SELFTEST_FAILURES = None
    gsb_metrics._SELFTEST_CONSECUTIVE = None
    gsb_metrics._SELFTEST_FAILING = None
    reg = CollectorRegistry()
    gsb_metrics.install(reg)

    monkeypatch.setenv("GRAPE_PROVIDER_MODE", "remote")
    monkeypatch.setattr(selftest, "get_service", lambda name: _FailingSvc(), raising=True)
    selftest.reset_selftest_state()

    assert selftest.run_selftest_once()["insight"] == "RuntimeError"
    text = generate_latest(reg).decode()
    assert 'gsb_selftest_failing{service="insight"} 0.0' in text   # 一轮失败还不够判定

    selftest.run_selftest_once()

    text = generate_latest(reg).decode()
    assert ('gsb_selftest_failures_total{method="aggregate_runtime_stats",service="insight"} 2.0'
            in text)
    assert 'gsb_selftest_consecutive_failures{service="insight"} 2.0' in text
    assert 'gsb_selftest_failing{service="insight"} 1.0' in text
    snap = selftest.selftest_snapshot()
    assert snap["insight"]["consecutive_failures"] == 2
    assert snap["insight"]["result"] == "RuntimeError"
    assert snap["insight"]["last_success_at"] == ""


def test_health_exposes_gsb_selftest(monkeypatch):
    from src.api import server_common
    from src.kernel.gsb import selftest

    monkeypatch.setenv("GRAPE_PROVIDER_MODE", "remote")
    monkeypatch.setattr(selftest, "get_service", lambda name: _FailingSvc(), raising=True)
    selftest.reset_selftest_state()
    selftest.run_selftest_once()

    app = FastAPI()
    server_common.attach_health(app, service_name="insight-server")
    body = TestClient(app).get("/health", headers={"x-real-ip": "127.0.0.1"}).json()

    assert body["status"] == "ok"                     # 自检失败不改 liveness
    assert body["gsb_selftest"]["insight"]["consecutive_failures"] == 1


def test_alert_rule_fires_on_two_consecutive_selftest_rounds():
    path = Path(__file__).resolve().parents[2] / "deploy" / "alerts.yml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    rules = [r for g in doc["groups"] for r in g["rules"] if r.get("alert") == "GrapeGsbSelftestFailing"]
    assert len(rules) == 1
    # 规则读进程判定后的 gsb_selftest_failing，轮次阈值只在自检模块定义一次
    assert rules[0]["expr"].strip() == "gsb_selftest_failing == 1"
    assert rules[0]["labels"]["severity"] == "warning"