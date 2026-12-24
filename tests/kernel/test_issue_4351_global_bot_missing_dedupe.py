from __future__ import annotations

import logging

import pytest

import src.kernel.token_resolver as TR


REPO = "gitee:grape-dev/grape-dsh"


class _Provider:

    provider_name = "gitee"

    def global_bot_status_meta_key(self) -> str:
        return "global_gitee_bot_token_status"


class _FakeTokensPort:

    def __init__(self) -> None:
        self.host_user_id: "str | int" = 0
        self.token = ""
        self.source: "str | object" = "none"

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
    from src.kernel.log_dedupe import WindowDeduper

    now = {"t": 1000.0}
    deduper = WindowDeduper(3600.0, clock=lambda: now["t"])
    monkeypatch.setattr(TR, "global_bot_missing_deduper", lambda: deduper)
    return now


def _alerts(caplog) -> list[str]:
    return [m for m in caplog.messages if "global bot token missing" in m]


def test_same_repo_provider_emits_once_per_window(clock, caplog):
    strat = TR.GlobalBotToken(_Provider())
    with caplog.at_level(logging.WARNING):
        for _ in range(13):
            assert strat.get_token(REPO) == ""
    alerts = _alerts(caplog)
    assert len(alerts) == 1, f"窗口内应只留首条，实际 {len(alerts)} 条: {alerts[:3]}"
    assert "provider=gitee" in alerts[0] and REPO in alerts[0]


def test_window_roll_emits_folded_summary_then_new_head(clock, caplog):
    strat = TR.GlobalBotToken(_Provider())
    with caplog.at_level(logging.WARNING):
        for _ in range(5):
            strat.get_token(REPO)
        clock["t"] += 3601.0
        strat.get_token(REPO)
    alerts = _alerts(caplog)
    assert len(alerts) == 3, f"期望 首条 + 汇总 + 新首条，实际 {alerts}"
    assert "另有 4 次同类告警已折叠" in alerts[1]
    assert "路径 A 仓库策略链将无可用凭据" in alerts[2]


def test_key_isolation_by_provider_and_repo(clock, caplog):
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
    fake_tokens.source = "none"
    strat = TR.GlobalBotToken(_Provider())
    with caplog.at_level(logging.WARNING):
        strat.get_token(REPO)
    alert = _alerts(caplog)[0]
    assert "结论=none" in alert, alert
    assert "PUT /api/admin/repo-platforms/gitee/bot" in alert, alert
    assert "meta global_bot_gitee_token" in alert, alert


def test_alert_names_undecryptable_platform_row(clock, caplog, fake_tokens):
    fake_tokens.source = "platform_row_undecryptable"
    strat = TR.GlobalBotToken(_Provider())
    with caplog.at_level(logging.WARNING):
        strat.get_token(REPO)
    alert = _alerts(caplog)[0]
    assert "结论=platform_row_undecryptable" in alert, alert
    assert "有密文但解密失败" in alert, alert
    assert "PUT /api/admin/repo-platforms/gitee/bot" in alert, alert


def test_source_probe_failure_does_not_break_resolution(clock, caplog, fake_tokens):

    def _boom(provider):
        raise RuntimeError("port unbound")

    fake_tokens.source = _boom
    strat = TR.GlobalBotToken(_Provider())
    with caplog.at_level(logging.WARNING):
        assert strat.get_token(REPO) == ""
    alert = _alerts(caplog)[0]
    assert "结论=unknown(RuntimeError)" in alert, alert


def test_path_b_repo_skips_alert_and_window(clock, caplog, fake_tokens):
    fake_tokens.host_user_id = 42
    strat = TR.GlobalBotToken(_Provider())
    with caplog.at_level(logging.WARNING):
        assert strat.get_token(REPO) == ""
    assert _alerts(caplog) == []
    assert TR.global_bot_missing_deduper().folded_total("gitee:grape-dev/grape-dsh") == 0


def test_reset_hook_clears_singleton_window():
    TR.global_bot_missing_deduper().note("gitee:acme/reset-probe")
    assert TR.global_bot_missing_deduper().active_keys()
    TR.reset_global_bot_missing_dedupe()
    assert TR.global_bot_missing_deduper().active_keys() == []
