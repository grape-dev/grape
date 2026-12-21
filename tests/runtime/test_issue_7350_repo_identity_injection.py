"""Issue #7350：REPO_FULL_NAME 非法注入拒绝 + 回退告警去重 + 可归因指标。

回归形态（prod 2026-12-17）：注入侧把账号名/纯属主名当成仓库全名
（``grape_bot``、``XOcto`` 等 22 种取值），``derive_repo_identity`` 静默回退
``repo_key``，1h 窗口回退 WARNING 峰值 156 条/10 分钟。

覆盖：
- 注入侧形态校验：非法值被拒绝并登记 ``grape_repo_identity_invalid_total{source,provider}``；
- 三元组回退：``REPO_FULL_NAME``/``REPO_OWNER``/``REPO_NAME`` 与 repo_key 裸全名一致；
- 回退 WARNING 按 (非法取值, repo_key) 在窗口内只输出一条；
- 合法全名 / provider 前缀 / GitLab 子组不误拒。
"""
import logging
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "../..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel import repo_identity_metrics as rim  # noqa: E402
from src.kernel import repo_key as rk  # noqa: E402


def _fresh_registry():
    """隔离指标收集器：清空已安装 registry，返回一个只被本用例写入的 registry。"""
    from prometheus_client import CollectorRegistry

    with rim._LOCK:
        rim._INSTALLS.clear()
    reg = CollectorRegistry()
    assert rim.install(reg) is True
    return reg


def _invalid_count(reg, source, provider="gitcode"):
    value = reg.get_sample_value(
        "grape_repo_identity_invalid_total",
        {"source": source, "provider": provider})
    return value or 0.0


class TestSanitizeInjectedRepoFullName:
    def test_account_name_rejected_and_falls_back_to_repo_key(self):
        reg = _fresh_registry()
        got = rk.sanitize_injected_repo_full_name(
            "grape_bot", "gitcode:grape-dev/grape", source="event_pipeline")
        assert got == "grape-dev/grape"
        assert _invalid_count(reg, "event_pipeline") == 1.0

    def test_xocto_account_name_rejected(self):
        reg = _fresh_registry()
        got = rk.sanitize_injected_repo_full_name(
            "XOcto", "gitcode:Nicholas1hzf/StreetViewGuess", source="executor")
        assert got == "Nicholas1hzf/StreetViewGuess"
        assert _invalid_count(reg, "executor") == 1.0

    def test_valid_full_name_passes_and_is_not_counted(self):
        reg = _fresh_registry()
        got = rk.sanitize_injected_repo_full_name(
            "Owner/Repo", "gitcode:Owner/Repo", source="executor")
        assert got == "Owner/Repo"
        assert _invalid_count(reg, "executor") == 0.0

    def test_provider_prefix_is_stripped(self):
        reg = _fresh_registry()
        got = rk.sanitize_injected_repo_full_name(
            "gitcode:Owner/Repo", "gitcode:Owner/Repo", source="takeover")
        assert got == "Owner/Repo"
        assert _invalid_count(reg, "takeover") == 0.0

    def test_gitlab_subgroup_full_name_is_valid(self):
        reg = _fresh_registry()
        got = rk.sanitize_injected_repo_full_name(
            "grp/sub/proj", "gitlab:grp/sub/proj", source="cloud_worker")
        assert got == "grp/sub/proj"
        assert _invalid_count(reg, "cloud_worker", provider="gitlab") == 0.0

    def test_pseudo_and_empty_values_are_untouched(self):
        reg = _fresh_registry()
        assert rk.sanitize_injected_repo_full_name("", "gitcode:a/b") == ""
        assert rk.sanitize_injected_repo_full_name(
            "chat:1", "chat:1", source="executor") == "chat:1"
        assert rim.install(reg) is False  # 幂等，仍无计数
        assert reg.get_sample_value("grape_repo_identity_invalid_total") is None


class TestFallbackWarningDedupe:
    def test_same_invalid_value_warns_once_per_window(self, caplog):
        rk.reset_repo_identity_fallback_dedupe()
        with caplog.at_level(logging.WARNING):
            for _ in range(3):
                assert rk.derive_repo_identity(
                    "grape_bot", "gitcode:grape-dev/grape") == (
                        "grape-dev/grape", "grape-dev", "grape")
        msgs = [r.getMessage() for r in caplog.records
                if "REPO_FULL_NAME missing/invalid" in r.getMessage()]
        assert len(msgs) == 1, msgs

    def test_different_invalid_value_warns_separately(self, caplog):
        rk.reset_repo_identity_fallback_dedupe()
        with caplog.at_level(logging.WARNING):
            rk.derive_repo_identity("grape_bot", "gitcode:grape-dev/grape")
            rk.derive_repo_identity("XOcto", "gitcode:grape-dev/grape")
        msgs = [r.getMessage() for r in caplog.records
                if "REPO_FULL_NAME missing/invalid" in r.getMessage()]
        assert len(msgs) == 2, msgs


class TestInjectionEntryPoints:
    def test_event_pipeline_triad_matches_repo_key(self):
        from src.domains.runtime.pipeline import event_pipeline as ep

        reg = _fresh_registry()
        _, ident = ep._repo_identity_env(
            "gitcode:grape-dev/grape", "grape_bot", where=" (test)")
        assert ident == {"REPO_FULL_NAME": "grape-dev/grape",
                         "REPO_OWNER": "grape-dev", "REPO_NAME": "grape"}
        assert _invalid_count(reg, "event_pipeline") == 1.0

    def test_executor_rejects_illegal_full_name(self):
        from src.domains.runtime.agents import executor as ex

        reg = _fresh_registry()
        env = {"REPO_FULL_NAME": "XOcto"}
        ex._fill_repo_identity_env(env, repo_key="gitcode:grape-dev/grape",
                                   label="[Agent:test] ")
        assert env == {"REPO_FULL_NAME": "grape-dev/grape",
                       "REPO_OWNER": "grape-dev", "REPO_NAME": "grape"}
        assert _invalid_count(reg, "executor") == 1.0

    def test_takeover_rejects_and_falls_back(self):
        from src.domains.runtime.engine import takeover as tko

        reg = _fresh_registry()
        env = {"REPO_FULL_NAME": "XOcto"}
        got = tko._sanitize_env_repo_full_name(env, "gitcode:grape-dev/grape")
        assert got == "grape-dev/grape"
        assert env["REPO_FULL_NAME"] == "grape-dev/grape"
        assert _invalid_count(reg, "takeover") == 1.0

    def test_takeover_drops_when_repo_key_underivable(self):
        from src.domains.runtime.engine import takeover as tko

        reg = _fresh_registry()
        env = {"REPO_FULL_NAME": "XOcto"}
        got = tko._sanitize_env_repo_full_name(env, "grape_bot")
        assert got == ""
        assert env["REPO_FULL_NAME"] == ""
        assert _invalid_count(reg, "takeover") == 1.0

    def test_cloud_worker_rejects_and_falls_back(self):
        from src.domains.runtime.engine import cloud_worker as cw

        reg = _fresh_registry()
        env = {"REPO_FULL_NAME": "XOcto"}
        got = cw._sanitize_env_repo_full_name(env, "gitcode:grape-dev/grape")
        assert got == "grape-dev/grape"
        assert env["REPO_FULL_NAME"] == "grape-dev/grape"
        assert _invalid_count(reg, "cloud_worker") == 1.0

    def test_cloud_worker_drops_when_repo_key_underivable(self):
        from src.domains.runtime.engine import cloud_worker as cw

        reg = _fresh_registry()
        env = {"REPO_FULL_NAME": "XOcto"}
        got = cw._sanitize_env_repo_full_name(env, "grape_bot")
        assert got == ""
        assert env["REPO_FULL_NAME"] == ""
        assert _invalid_count(reg, "cloud_worker") == 1.0

    def test_scheduler_rejects_and_falls_back(self):
        from src.domains.runtime.engine import scheduler as sc

        reg = _fresh_registry()
        repository = sc._sanitize_autopilot_repository(
            "XOcto", "gitcode:grape-dev/grape")
        assert repository == "grape-dev/grape"
        assert _invalid_count(reg, "scheduler") == 1.0

    def test_scheduler_drops_when_repo_key_underivable(self):
        from src.domains.runtime.engine import scheduler as sc

        reg = _fresh_registry()
        repository = sc._sanitize_autopilot_repository("XOcto", "grape_bot")
        assert repository == ""
        assert _invalid_count(reg, "scheduler") == 1.0