"""Issue #7717：worker→业务 API 基址 degraded 恢复 + 平台/环境失败不计 worker 健康分。

现场：派发侧从服务端视角探测业务 API 候选全部失败 → 注入空 GRAPE_SERVER_URL +
degraded 标记 → worker 拿到任务后 fail-closed 报 `server_url_degraded`。该失败既被
记为 worker 自因失败拖低健康分（low_score 拒派），又抹掉了 claim 已回填的
worker 实际可达地址。覆盖：

- degraded 任务在 worker 侧以 claim 实证地址探测成功 → 恢复业务基址并清 degraded；
- 探测失败 → 保持 degraded，下游继续 fail-closed；
- `server_url_degraded` 失败记为 platform_environment，不计入 worker 健康失败预算
  （新行按类别、历史空类别行按 errors 回溯识别）。
"""
from datetime import datetime, timedelta, timezone

import pytest

from src.kernel import prompt_builder as pb
from src.domains.runtime.engine import health_scorer
from src.domains.runtime.engine import failure_accounting as fa


@pytest.fixture(autouse=True)
def _clean_probe_cache():
    pb._clear_business_probe_cache()
    yield
    pb._clear_business_probe_cache()


def _degraded_env(base=""):
    env = {
        "GRAPE_SERVER_URL": base,
        "RUNTIME_SERVER_URL": "http://10.0.0.9:8083",
        "GRAPE_VCS_BASE_URL": base,
        "GRAPE_ISSUE_BASE_URL": base,
        "GRAPE_A2A_BASE_URL": "http://10.0.0.9:8083",
    }
    if not base:
        env[pb.SERVER_URL_DEGRADED_ENV] = "1"
    return env


def _probe_stub(ok_map):
    def _run(base, budget):
        ok = bool(ok_map.get(base.rstrip("/"), False))
        return ok, {"base": base, "stages": [{"stage": "health", "ok": ok}],
                    "elapsed_ms": 1.0}
    return _run


class TestDegradedBaseRecovery:
    def test_recovers_when_claim_base_reachable(self, monkeypatch):
        claim_base = "http://10.0.0.9:8083"
        monkeypatch.setattr(pb, "_run_business_probe_attempt",
                            _probe_stub({claim_base: True}))
        env = _degraded_env()
        recovered = pb.recover_degraded_business_base(env, claim_base, "http://10.0.0.9:8083")
        assert recovered == claim_base
        assert env["GRAPE_SERVER_URL"] == claim_base
        assert pb.SERVER_URL_DEGRADED_ENV not in env
        assert env["GRAPE_VCS_BASE_URL"] == claim_base

    def test_keeps_degraded_when_unreachable(self, monkeypatch):
        monkeypatch.setattr(pb, "_run_business_probe_attempt", _probe_stub({}))
        env = _degraded_env()
        recovered = pb.recover_degraded_business_base(env, "http://10.0.0.9:8083")
        assert recovered == ""
        assert env["GRAPE_SERVER_URL"] == ""
        assert env[pb.SERVER_URL_DEGRADED_ENV] == "1"

    def test_noop_when_not_degraded(self, monkeypatch):
        calls = []

        def _run(base, budget):
            calls.append(base)
            return True, {}

        monkeypatch.setattr(pb, "_run_business_probe_attempt", _run)
        env = {"GRAPE_SERVER_URL": "http://10.0.0.9:8083"}
        assert pb.recover_degraded_business_base(env, "http://10.0.0.9:8083") == ""
        assert calls == []


def _row(*, category="", errors=None, result_text="", hours_ago=1, status="failed",
         exit_code=-1):
    ts = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()
    return (status, ts, exit_code, category, "t_7717", result_text, errors)


class TestPlatformFailureHealthExclusion:
    def test_categorised_row_excluded_from_failure_budget(self):
        rows = [
            _row(category=fa.PLATFORM_ENVIRONMENT_FAILURE_CATEGORY),
            _row(category="", errors='[{"error_code": "server_url_degraded"}]'),
            _row(category="", result_text="[server_url_degraded] 不可用"),
            _row(category="", hours_ago=2),
        ]
        agg = health_scorer._aggregate_task_rows(rows, "2020-01-01T00:00:00")
        assert agg["failed_platform"] == 2
        assert agg["failed"] == 2
        assert agg["consecutive_failures"] == 2

    def test_classifier_matches_structured_code_only(self):
        assert fa.is_platform_environment_failure(error_code="server_url_degraded")
        assert fa.is_platform_environment_failure(
            errors='[{"error_code": "server_url_missing"}]')
        assert not fa.is_platform_environment_failure(
            errors='[{"message": "server_url_degraded"}]')
        assert not fa.is_platform_environment_failure(
            error_code="", errors='["[server_url_degraded] 路由不可达"]')
        assert not fa.is_platform_environment_failure(errors=None)
