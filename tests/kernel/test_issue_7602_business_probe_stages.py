"""Issue #7602：业务 API 注入守护的分阶段预算与 budget_exhausted 归因。

现场：`health` 阶段在 3s 共享预算上超时用满全部剩余时间，`issues` 探针只走到
`remaining < 0.05` 的防御分支，被记成 `skipped:budget_exhausted`（0.0ms），守护
恒退化 degraded、真实归因（denied / frontend_takeover）读不出，且 skipped 照样
递增 fail_streak。

覆盖：
- `health` 吃满自身预算而 `issues` 可达 → 仍判可达，`issues` 拿到 ≥ budget/2；
- 预算耗尽路径不再输出 `skipped:budget_exhausted`，`issues` stage 带 status/attribution；
- 纯 `budget_exhausted` 不递增 fail_streak（不冒充真实失败）；
- 纯 `budget_exhausted` 的告警保持 WARNING、文案指向预算而非候选被拒；
- 全部候选 403 拒绝记 `denied_degraded`，混合失败仍记 `degraded`；
- 阶段归因指标可区分 reachable / denied / frontend_takeover / timeout / budget_exhausted。
"""
import logging
import time
from contextlib import ExitStack
from unittest.mock import patch

import pytest
from prometheus_client import CollectorRegistry

from src.kernel import business_api_probe_metrics as bm
from src.kernel import prompt_builder as pb

DENIED_BASE = "https://denied.grape.example.com"
FRONT_BASE = "https://admin.grape.example.com"
STARVED_BASE = "https://starved.grape.example.com"
SLOW_BASE = "https://slow.grape.example.com"


@pytest.fixture(autouse=True)
def _clean_state():
    pb._clear_business_probe_cache()
    yield
    pb._clear_business_probe_cache()


@pytest.fixture()
def registry():
    """装一份独立 CollectorRegistry，读完标签值后还原模块级收集器。"""
    reg = CollectorRegistry()
    old = (bm._PROBE, bm._FALLBACK, bm._INJECT_FAIL,
           bm._STAGE_PROBE, bm._STAGE_BUDGET, bm._INSTALL_REGISTRY)
    bm._PROBE = bm._FALLBACK = bm._INJECT_FAIL = None
    bm._STAGE_PROBE = bm._STAGE_BUDGET = bm._INSTALL_REGISTRY = None
    bm.install(reg)
    yield reg
    bm._PROBE, bm._FALLBACK, bm._INJECT_FAIL, \
        bm._STAGE_PROBE, bm._STAGE_BUDGET, bm._INSTALL_REGISTRY = old


def _stages(base):
    return {s["stage"]: s for s in pb._probe_detail(base).get("stages") or []}


def _resolve_starved(base=STARVED_BASE):
    """在候选链只含 `base` 的远程 runtime 下走一次 _resolve_business_base。"""
    patches = (
        patch("src.domains.mgmt.user.db.get_business_api_url_explicit", return_value=base),
        patch("src.domains.mgmt.user.db.get_business_api_url", return_value=base),
        patch("src.domains.mgmt.user.db.get_server_base_url", return_value=base),
        patch("src.domains.mgmt.user.db.get_worker_connect_url", return_value=""),
        patch.object(pb, "_runtime_is_local", return_value=False),
        patch.object(pb, "_local_business_base", return_value="http://127.0.0.1:8081"),
    )
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        return pb._resolve_business_base(7)


def _record_guard_failure(caplog):
    return [r for r in caplog.records
            if "business API injection guard failed" in r.getMessage()][-1]


class TestStageBudget:
    def test_slow_health_still_reaches_issues_probe(self):
        """health 吃满本阶段预算而 issues 可达 → 仍判可达，issues 预算 ≥ budget/2。"""
        seen = {}

        def slow_health(_base, timeout):
            seen["health"] = timeout
            time.sleep(timeout)
            return pb._StageOutcome(False, 0)

        def reachable_issues(_base, timeout):
            seen["issues"] = timeout
            return pb._StageOutcome(True, 200)

        budget = pb._business_probe_timeout()
        with patch.object(pb, "_probe_health", side_effect=slow_health), \
             patch.object(pb, "_probe_business_issues", side_effect=reachable_issues):
            assert pb._probe_business_api(DENIED_BASE) is True

        assert seen["health"] <= budget / 3 + 0.05
        assert seen["issues"] >= budget / 2
        assert _stages(DENIED_BASE)["issues"]["status"] == 200


class TestBudgetExhaustedAttribution:
    def test_exhausted_issues_stage_keeps_status_and_attribution(self):
        """health 超时吃满总预算时，issues 记 budget_exhausted/probe_budget 而非 skipped。"""
        budget = 0.6

        def starving_health(_base, timeout):
            time.sleep(timeout + budget)
            return pb._StageOutcome(False, 0)

        with patch.object(pb, "_business_probe_timeout", return_value=budget), \
             patch.object(pb, "_probe_health", side_effect=starving_health), \
             patch.object(pb, "_probe_business_issues",
                          side_effect=AssertionError("预算耗尽时不应发起 issues 探测")):
            assert pb._probe_business_api(STARVED_BASE) is False

        issues = _stages(STARVED_BASE)["issues"]
        assert issues["status"] == 0
        assert issues["attribution"] == "probe_budget"
        assert issues["error_type"] == "budget_exhausted"
        rendered = pb._format_probe_stages(pb._probe_detail(STARVED_BASE))
        assert "skipped:" not in rendered
        assert "issues=budget_exhausted/probe_budget" in rendered

    def test_pure_budget_exhaustion_does_not_increment_fail_streak(self):
        """纯预算耗尽没有发生任何真实判定 → 不计入 fail_streak，仍返回不可达。"""
        with patch.object(pb, "_business_probe_timeout", return_value=0.04), \
             patch.object(pb, "_probe_health", return_value=False), \
             patch.object(pb, "_probe_business_issues", return_value=False):
            for _ in range(3):
                with pb._business_probe_lock:
                    pb._business_probe_cache.pop(STARVED_BASE, None)
                assert pb._probe_business_api(STARVED_BASE) is False

        assert pb._probe_fail_streak(STARVED_BASE) == 0
        assert {s["error_type"] for s in pb._probe_detail(STARVED_BASE)["stages"]} \
            == {"budget_exhausted"}


class TestBudgetExhaustedLogging:
    def test_repeated_budget_exhaustion_stays_warning(self, caplog):
        """预算耗尽不是「首次失败」：每个窗口保持 WARNING，文案指向预算而非候选被拒。"""
        with caplog.at_level(logging.WARNING, logger="devops-bot"), \
             patch.object(pb, "_business_probe_timeout", return_value=0.04):
            levels, messages = [], []
            for _ in range(3):
                pb._clear_business_probe_cache()
                assert _resolve_starved() == ("", "degraded")
                record = _record_guard_failure(caplog)
                levels.append(record.levelno)
                messages.append(record.getMessage())

        assert levels == [logging.WARNING] * 3
        assert "probe budget was exhausted" in messages[-1]
        assert "probed and rejected" not in messages[-1]
        assert pb._probe_fail_streak(STARVED_BASE) == 0

    def test_mixed_real_timeout_and_budget_exhaustion_rises_error(self, caplog):
        """health 真实 timeout + issues 预算耗尽：已发生真实判定 → 计数并按阈值升 ERROR。"""
        budget = 0.6

        def starving_health(_base, timeout):
            time.sleep(timeout + budget)
            return pb._StageOutcome(False, 0)

        with caplog.at_level(logging.WARNING, logger="devops-bot"), \
             patch.object(pb, "_business_probe_timeout", return_value=budget), \
             patch.object(pb, "_probe_health", side_effect=starving_health), \
             patch.object(pb, "_probe_business_issues",
                          side_effect=AssertionError("预算耗尽时不应发起 issues 探测")):
            levels = []
            for _ in range(3):
                with pb._business_probe_lock:
                    pb._business_probe_cache.pop(STARVED_BASE, None)
                pb._guard_log_deduper.reset()
                assert _resolve_starved() == ("", "degraded")
                record = _record_guard_failure(caplog)
                levels.append(record.levelno)
                if record.levelno == logging.ERROR:
                    assert "probe budget was exhausted" not in record.getMessage()

        assert levels == [logging.ERROR, logging.WARNING, logging.ERROR]
        assert pb._probe_fail_streak(STARVED_BASE) == 3


class TestFallbackReason:
    def test_denied_only_is_denied_degraded_mixed_stays_degraded(self, registry):
        """全部候选 403 拒绝记 denied_degraded；混入其它拒绝仍记泛化 degraded。"""
        with patch.object(pb, "_probe_business_api", return_value=False), \
             patch.object(pb, "_probe_detail",
                          return_value={"attribution": bm.ATTRIBUTION_DENIED}):
            assert _resolve_starved() == ("", "degraded")

        def _fallback(reason):
            return registry.get_sample_value(
                "grape_business_api_guard_fallback_total", {"reason": reason}) or 0.0

        assert _fallback(bm.REASON_DENIED_DEGRADED) == 1.0
        assert _fallback(bm.REASON_DEGRADED) == 0.0

        with patch.object(pb, "_probe_business_api", return_value=False), \
             patch.object(pb, "_probe_detail",
                          return_value={"attribution": bm.ATTRIBUTION_FRONTEND_TAKEOVER}):
            assert _resolve_starved() == ("", "degraded")

        assert _fallback(bm.REASON_DENIED_DEGRADED) == 1.0
        assert _fallback(bm.REASON_DEGRADED) == 1.0


class TestStageAttributionMetrics:
    def _stage(self, reg, stage, outcome, attribution):
        return reg.get_sample_value("grape_business_api_probe_stage_total",
                                    {"stage": stage, "outcome": outcome,
                                     "attribution": attribution}) or 0.0

    def test_attribution_is_distinguishable(self, registry):
        with patch.object(pb, "_probe_health",
                          return_value=pb._StageOutcome(True, 200)):
            assert pb._probe_business_api(SLOW_BASE) is True
        assert self._stage(registry, "health", bm.STAGE_OUTCOME_REACHABLE,
                           bm.STAGE_ATTRIBUTION_NONE) == 1.0

        with patch.object(pb, "_http_json_status", return_value=(403, "<html/>")):
            assert pb._probe_business_api(DENIED_BASE) is False
        assert self._stage(registry, "health", bm.STAGE_OUTCOME_UNREACHABLE,
                           bm.STAGE_ATTRIBUTION_DENIED) == 1.0
        assert self._stage(registry, "issues", bm.STAGE_OUTCOME_UNREACHABLE,
                           bm.STAGE_ATTRIBUTION_DENIED) == 1.0

        with patch.object(pb, "_http_json_status", return_value=(404, None)):
            assert pb._probe_business_api(FRONT_BASE) is False
        assert self._stage(registry, "health", bm.STAGE_OUTCOME_UNREACHABLE,
                           bm.STAGE_ATTRIBUTION_FRONTEND_TAKEOVER) == 1.0

        def slow_health(_base, timeout):
            time.sleep(timeout)
            return pb._StageOutcome(False, 0)

        pb._clear_business_probe_cache()
        # #7390 集成：timeout 属瞬时类会触发重试，每次 attempt 都各记一次 stage 样本。
        with patch.object(pb, "_business_probe_timeout", return_value=0.6), \
             patch.object(pb, "_BUSINESS_PROBE_RETRY_BACKOFFS", ()), \
             patch.object(pb, "_probe_health", side_effect=slow_health), \
             patch.object(pb, "_probe_business_issues",
                          return_value=pb._StageOutcome(False, 0)):
            assert pb._probe_business_api(SLOW_BASE) is False
        assert self._stage(registry, "health", bm.STAGE_OUTCOME_UNREACHABLE,
                           bm.STAGE_ATTRIBUTION_TIMEOUT) == 1.0

    def test_stage_budget_exhausted_is_counted(self, registry):
        with patch.object(pb, "_business_probe_timeout", return_value=0.04), \
             patch.object(pb, "_probe_health", return_value=False), \
             patch.object(pb, "_probe_business_issues", return_value=False):
            assert pb._probe_business_api(STARVED_BASE) is False
        for stage in ("health", "issues"):
            assert registry.get_sample_value(
                "grape_business_api_probe_stage_budget_exhausted_total",
                {"stage": stage}) == 1.0
            assert self._stage(registry, stage, bm.STAGE_OUTCOME_BUDGET_EXHAUSTED,
                               bm.STAGE_ATTRIBUTION_BUDGET_EXHAUSTED) == 1.0