"""Issue #4351：D91「缺全局 bot token」告警按 (provider, repo_key) 窗口去重用例。

现状（生产 2026-11-25 11:00-12:00 CST）：`grape-dsh` 单个仓库被反复请求，
`GlobalBotToken._fetch` 每次解析打一条 WARNING → 54 条/小时，唯一观测点自己成了噪声。

验收口径：1 小时窗口内 ≤1 条；窗口滚动补「上一窗口另有 N 次已折叠」汇总，
周期性复发仍可见（固定窗口去重，不是永久抑制 —— 同 #3759）。
"""
from __future__ import annotations

import logging

import pytest

import src.kernel.token_resolver as TR


REPO = "gitee:grape-dev/grape-dsh"


class _Provider:
    """最小 provider 桩：只提供告警/去重消费的两个字段。"""

    provider_name = "gitee"

    def global_bot_status_meta_key(self) -> str:
        return "global_gitee_bot_token_status"


@pytest.fixture
def clock(monkeypatch):
    """假时钟 + 独立去重器（不 sleep、不跨用例串状态）。"""
    from src.kernel.log_dedupe import WindowDeduper

    now = {"t": 1000.0}
    deduper = WindowDeduper(3600.0, clock=lambda: now["t"])
    monkeypatch.setattr(TR, "global_bot_missing_deduper", lambda: deduper)
    # 来源链与 token 读取都走端口：打桩成「三处皆空」
    monkeypatch.setattr(TR._tokens, "get_global_bot_token_for", lambda provider: "")
    monkeypatch.setattr(TR._tokens, "global_bot_token_source", lambda provider: "none")
    monkeypatch.setattr(TR._tokens, "get_host_user_id", lambda repo_key: 0)  # 路径 A
    return now


def _alerts(caplog) -> list[str]:
    return [m for m in caplog.messages if "global bot token missing" in m]


def test_same_repo_provider_emits_once_per_window(clock, caplog):
    """同 (provider, repo_key) 窗口内 N 次解析 → 1 条 WARNING（其余只计数）。"""
    strat = TR.GlobalBotToken(_Provider())
    with caplog.at_level(logging.WARNING):
        for _ in range(13):  # 生产 1 小时同类告警量级
            assert strat.get_token(REPO) == ""
    alerts = _alerts(caplog)
    assert len(alerts) == 1, f"窗口内应只留首条，实际 {len(alerts)} 条: {alerts[:3]}"
    assert "provider=gitee" in alerts[0] and REPO in alerts[0]


def test_window_roll_emits_folded_summary_then_new_head(clock, caplog):
    """窗口滚动：先补上一窗口折叠数汇总，再输出新首条（不静默丢观测）。"""
    strat = TR.GlobalBotToken(_Provider())
    with caplog.at_level(logging.WARNING):
        for _ in range(5):
            strat.get_token(REPO)
        clock["t"] += 3601.0  # 窗口滚动
        strat.get_token(REPO)
    alerts = _alerts(caplog)
    assert len(alerts) == 3, f"期望 首条 + 汇总 + 新首条，实际 {alerts}"
    assert "另有 4 次同类告警已折叠" in alerts[1]
    assert "路径 A 仓库策略链将无可用凭据" in alerts[2]


def test_key_isolation_by_provider_and_repo(clock, caplog):
    """不同 repo_key / provider 各自独立成条（去重按 (provider, repo_key)，不串号）。"""
    gitee = TR.GlobalBotToken(_Provider())

    class _GitLab(_Provider):
        provider_name = "gitlab"

        def global_bot_status_meta_key(self) -> str:
            return "global_gitlab_bot_token_status"

    gitlab = TR.GlobalBotToken(_GitLab())
    with caplog.at_level(logging.WARNING):
        gitee.get_token(REPO)
        gitee.get_token("gitee:grape-dev/other")
        gitlab.get_token("gitlab:grape-dev/grape-dsh")
    assert len(_alerts(caplog)) == 3


def test_alert_carries_source_conclusion_and_repair_entry(clock, caplog, monkeypatch):
    """告警必须自带来源结论 + 修复入口（「空串不再静默」的可执行形态）。"""
    monkeypatch.setattr(TR._tokens, "global_bot_token_source", lambda provider: "none")
    strat = TR.GlobalBotToken(_Provider())
    with caplog.at_level(logging.WARNING):
        strat.get_token(REPO)
    alert = _alerts(caplog)[0]
    assert "结论=none" in alert, alert
    assert "PUT /api/admin/repo-platforms/gitee/bot" in alert, alert
    assert "meta global_bot_gitee_token" in alert, alert


def test_source_probe_failure_does_not_break_resolution(clock, caplog, monkeypatch):
    """来源归因自身异常 → 降级 unknown，但解析语义（返回空串/告警）不变。"""

    def _boom(provider):
        raise RuntimeError("port unbound")

    monkeypatch.setattr(TR._tokens, "global_bot_token_source", _boom)
    strat = TR.GlobalBotToken(_Provider())
    with caplog.at_level(logging.WARNING):
        assert strat.get_token(REPO) == ""
    alert = _alerts(caplog)[0]
    assert "结论=unknown(RuntimeError)" in alert, alert


def test_path_b_repo_skips_alert_and_window(clock, caplog, monkeypatch):
    """路径 B 仓库按原语义直接空返回，不进告警（去重窗口也不被占用）。"""
    monkeypatch.setattr(TR._tokens, "get_host_user_id", lambda repo_key: 42)
    strat = TR.GlobalBotToken(_Provider())
    with caplog.at_level(logging.WARNING):
        assert strat.get_token(REPO) == ""
    assert _alerts(caplog) == []
    assert TR.global_bot_missing_deduper().folded_total("gitee:grape-dev/grape-dsh") == 0


def test_reset_hook_clears_singleton_window():
    """`reset_global_bot_missing_dedupe()` 清空进程内窗口（运维/测试复位入口）。"""
    TR.global_bot_missing_deduper().note("gitee:acme/reset-probe")
    assert TR.global_bot_missing_deduper().active_keys()
    TR.reset_global_bot_missing_dedupe()
    assert TR.global_bot_missing_deduper().active_keys() == []
