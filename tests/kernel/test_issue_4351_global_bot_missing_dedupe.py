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


class _FakeTokensPort:
    """`tokens` 端口替身：本文件只消费这三个符号，显式列全。

    为什么不用 `monkeypatch.setattr(TR._tokens, ...)`：端口模块是 PEP 562 转发器，
    `monkeypatch` 会在模块上留下**真实属性**，teardown 还原的是「当时的转发结果」
    而非「无此属性」——此后该名字恒指向旧实现，同进程后续用例再 patch 实现模块
    也不再生效（实测污染
    `tests/runtime/test_s118_strategy_path_tiering.py::test_uc22_path_tiering_behavior`）。
    直接绑端口替身则按快照还原，跨用例零残留。
    """

    def __init__(self) -> None:
        self.host_user_id: "str | int" = 0  # 路径 A
        self.token = ""
        self.source: "str | object" = "none"  # str 或可调用（模拟来源探测爆炸）

    def get_host_user_id(self, repo_key: str):
        return self.host_user_id

    def get_global_bot_token_for(self, provider: str) -> str:
        return self.token

    def global_bot_token_source(self, provider: str):
        if callable(self.source):
            return self.source(provider)
        return self.source


@pytest.fixture
def fake_tokens():
    """把 `tokens` 端口换成替身，用例结束按快照还原（端口是进程级绑定）。

    走 `ports.tokens.bind()`（等价于直连注册表：`_Registry.bind` 自身就会重放
    `_POST_BIND_HOOKS`，两边都会触发装配层 on_bind 钩子，其建表灌入有幂等闸，
    测试替身无害）；差别只在少一层包装。
    """
    from src.kernel.ports import tokens as tokens_port
    from src.kernel.ports._base import PortNotBound, get_binding

    try:
        prev = get_binding("tokens")
    except PortNotBound:
        prev = None
    fake = _FakeTokensPort()
    tokens_port.bind(fake, replace=True)
    try:
        yield fake
    finally:
        if prev is not None:
            tokens_port.bind(prev, replace=True)


@pytest.fixture
def clock(monkeypatch, fake_tokens):
    """假时钟 + 独立去重器（不 sleep、不跨用例串状态）。"""
    from src.kernel.log_dedupe import WindowDeduper

    now = {"t": 1000.0}
    deduper = WindowDeduper(3600.0, clock=lambda: now["t"])
    monkeypatch.setattr(TR, "global_bot_missing_deduper", lambda: deduper)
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


def test_alert_carries_source_conclusion_and_repair_entry(clock, caplog, fake_tokens):
    """告警必须自带来源结论 + 修复入口（「空串不再静默」的可执行形态）。"""
    fake_tokens.source = "none"
    strat = TR.GlobalBotToken(_Provider())
    with caplog.at_level(logging.WARNING):
        strat.get_token(REPO)
    alert = _alerts(caplog)[0]
    assert "结论=none" in alert, alert
    assert "PUT /api/admin/repo-platforms/gitee/bot" in alert, alert
    assert "meta global_bot_gitee_token" in alert, alert


def test_alert_names_undecryptable_platform_row(clock, caplog, fake_tokens):
    """复审 Required 的观测面：平台行密文解不开时，告警必须点明「有密文但解密失败」。

    `none`（三处皆空）与 `platform_row_undecryptable`（有配置却拿不到）处置动作不同，
    折叠成同一句话会让运维按「没配」去重复写同一份坏密文。
    """
    fake_tokens.source = "platform_row_undecryptable"
    strat = TR.GlobalBotToken(_Provider())
    with caplog.at_level(logging.WARNING):
        strat.get_token(REPO)
    alert = _alerts(caplog)[0]
    assert "结论=platform_row_undecryptable" in alert, alert
    assert "有密文但解密失败" in alert, alert
    assert "PUT /api/admin/repo-platforms/gitee/bot" in alert, alert


def test_source_probe_failure_does_not_break_resolution(clock, caplog, fake_tokens):
    """来源归因自身异常 → 降级 unknown，但解析语义（返回空串/告警）不变。"""

    def _boom(provider):
        raise RuntimeError("port unbound")

    fake_tokens.source = _boom
    strat = TR.GlobalBotToken(_Provider())
    with caplog.at_level(logging.WARNING):
        assert strat.get_token(REPO) == ""
    alert = _alerts(caplog)[0]
    assert "结论=unknown(RuntimeError)" in alert, alert


def test_path_b_repo_skips_alert_and_window(clock, caplog, fake_tokens):
    """路径 B 仓库按原语义直接空返回，不进告警（去重窗口也不被占用）。"""
    fake_tokens.host_user_id = 42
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