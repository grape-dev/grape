"""B2：非超时数值「默认值 + env 可配」回归看护（2026-12-24）。

覆盖各常量组，每组断言三件事（按常量分组，不逐值单开用例）：

- env 覆盖生效（调用时解析，无需重载模块 / 重启）；
- 非法或空白值回落默认（沿用 ``src/kernel/env_values`` 口径，不抛异常）；
- 低于下限夹紧（0/负数不得把窗口打成 0 或误杀健康 job）。

常量本身是文档默认值（对外 import 面，不随 env 变化）；来源（五源）与实测状态见
设计文档 §10.22.13「数值来源与调优」，逐值注在常量旁。
"""
from __future__ import annotations

import pytest

from src.api import frontend_flags as ff
from src.domains.mgmt.admin import executor_precheck as ep
from src.domains.mgmt.admin import global_workers_probe as gwp
from src.domains.mgmt.admin import global_workers_support as gws
from src.domains.mgmt.admin import global_workers_templates as gwt
from src.domains.runtime.migrations import sandbox_origin_backfill_batched as sob
from src.kernel import background as bg
from src.domains.mgmt.routes import devbox
from src.domains.mgmt.user import repo_manager as rm
from src.kernel import sandbox_orphan as so
from src.kernel import worker_job_contract as wjc

_ENVS = (
    "WORKER_CLAIM_LIMIT_MAX",
    "WORKER_JOB_MAX_ATTEMPTS",
    "WORKER_JOB_MAX_ATTEMPTS_MAX",
    "SANDBOX_ORIGIN_BACKFILL_BATCH",
    "WORKER_JOB_RETRY_BACKOFF_SEC",
    "WORKER_JOB_RETRY_BACKOFF_CAP_SEC",
    "CLOUD_SANDBOX_DESYNC_GRACE_S",
    "CLOUD_SANDBOX_DESYNC_GRACE_MIN_S",
    "DEVBOX_REISSUE_COOLDOWN_SEC",
    "DEVBOX_REISSUE_MAX_PER_HOUR",
    "DEVBOX_REISSUE_STALE_SEC",
    "DEVBOX_MINT_LOCK_TTL_SEC",
    "DEVBOX_MINT_LOCK_WAIT_SEC",
    "PROBE_EVENT_RETENTION_DAYS",
    "SCAN_JOB_RETENTION_DAYS",
    "WORKER_MAINTENANCE_PURGE_INTERVAL_SEC",
    "WORKER_CAPABILITY_STALE_HEARTBEATS",
    "PROBE_CONNECTION_FRESH_SEC",
    "BACKGROUND_MAX_TRACKED",
    "TEMPLATE_JOB_LOOKUP_LIMIT",
    "TEMPLATE_DELETE_CHUNK",
    "SCAN_WAIT_BACKOFF_FIRST_SEC",
    "SCAN_WAIT_BACKOFF_MAX_SEC",
    "PROBE_PROVIDER_MAX_CONCURRENCY",
    "GITHUB_GET_ATTEMPTS",
    "GITHUB_RETRY_BACKOFF_BASE_SECONDS",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in _ENVS:
        monkeypatch.delenv(name, raising=False)
    yield


def test_documented_defaults_are_stable():
    """常量是 §10.22.13 登记的默认值（import 面），不得被 env 悄悄改写。"""
    assert wjc.CLAIM_LIMIT_MAX == 100
    assert wjc.MAX_ATTEMPTS_DEFAULT == 5
    assert wjc.MAX_ATTEMPTS_MAX == 20
    assert sob.BATCH == 500
    assert wjc.RETRY_BACKOFF_SCHEDULE == (5, 15, 60, 300)
    assert wjc.RETRY_BACKOFF_CAP_SEC == 600
    assert so.DESYNC_GRACE_MIN_S == 30
    assert so.DEFAULT_DESYNC_GRACE_S == 120
    assert devbox._REISSUE_COOLDOWN_S == 60.0
    assert devbox._REISSUE_MAX_PER_HOUR == 3
    assert devbox._REISSUE_STALE_S == 120.0
    assert devbox._MINT_LOCK_TTL_S == 180
    assert devbox._MINT_LOCK_WAIT_S == 45.0
    assert gws.PROBE_EVENT_RETENTION_DAYS_DEFAULT == 30
    assert gws.SCAN_JOB_RETENTION_DAYS_DEFAULT == 30
    assert gws.MAINTENANCE_PURGE_INTERVAL_SEC == 3600
    assert ep.CAPABILITY_STALE_HEARTBEAT_MULTIPLIER == 2
    assert ep._CONNECTION_FRESH_SEC_DEFAULT == 1800
    assert bg._MAX_TRACKED == 256
    assert gwt._TEMPLATE_JOB_LOOKUP_LIMIT == 500
    assert gwt._TEMPLATE_DELETE_CHUNK == 500
    assert gwt._SCAN_WAIT_BACKOFF_FIRST_SEC == 0.2
    assert gwt._SCAN_WAIT_BACKOFF_MAX_SEC == 1.6
    assert gwp._PROBE_PROVIDER_MAX_CONCURRENCY_DEFAULT == 2
    assert not hasattr(rm, "_GITHUB_RETRY_DEFAULTS")


# ── 组 1：worker job claim / 重试 ────────────────────────────────────────────
def test_worker_job_env_override(monkeypatch):
    monkeypatch.setenv("WORKER_CLAIM_LIMIT_MAX", "40")
    monkeypatch.setenv("WORKER_JOB_MAX_ATTEMPTS", "9")
    monkeypatch.setenv("WORKER_JOB_RETRY_BACKOFF_SEC", "2,4,8")
    monkeypatch.setenv("WORKER_JOB_RETRY_BACKOFF_CAP_SEC", "120")
    assert wjc.claim_limit_max() == 40
    assert wjc.claim_limit(1000) == 40
    assert wjc.max_attempts_default() == 9
    assert wjc.max_attempts_value() == 9
    assert wjc.retry_backoff_schedule() == (2, 4, 8)
    assert [wjc.retry_backoff_seconds(n) for n in (1, 2, 3)] == [2, 4, 8]
    assert wjc.retry_backoff_seconds(4) == 120


@pytest.mark.parametrize("bad", ["abc", "", "  ", "1.5"])
def test_worker_job_invalid_falls_back(monkeypatch, bad):
    for name in ("WORKER_CLAIM_LIMIT_MAX", "WORKER_JOB_MAX_ATTEMPTS",
                 "WORKER_JOB_RETRY_BACKOFF_SEC",
                 "WORKER_JOB_RETRY_BACKOFF_CAP_SEC"):
        monkeypatch.setenv(name, bad)
    assert wjc.claim_limit_max() == 100
    assert wjc.max_attempts_default() == 5
    assert wjc.retry_backoff_schedule() == (5, 15, 60, 300)
    assert wjc.retry_backoff_cap_seconds() == 600


def test_worker_job_malformed_schedule_falls_back(monkeypatch):
    """任一项非法 → 整条回落默认（不得半截生效）。"""
    for raw in ("5,,15", "5,abc,60", "5;15"):
        monkeypatch.setenv("WORKER_JOB_RETRY_BACKOFF_SEC", raw)
        assert wjc.retry_backoff_schedule() == (5, 15, 60, 300)


def test_worker_job_floor_clamped(monkeypatch):
    monkeypatch.setenv("WORKER_CLAIM_LIMIT_MAX", "0")
    monkeypatch.setenv("WORKER_JOB_MAX_ATTEMPTS", "-3")
    monkeypatch.setenv("WORKER_JOB_RETRY_BACKOFF_SEC", "0,-5")
    monkeypatch.setenv("WORKER_JOB_RETRY_BACKOFF_CAP_SEC", "0")
    assert wjc.claim_limit_max() == 1
    assert wjc.claim_limit(5) == 1, "上限夹到 1 后，claim limit 不得绕过"
    assert wjc.max_attempts_default() == 1
    assert wjc.retry_backoff_schedule() == (1, 1)
    assert wjc.retry_backoff_cap_seconds() == 1


# ── 组 2：desync 结算宽限 ────────────────────────────────────────────────────
def test_desync_grace_env_override(monkeypatch):
    monkeypatch.setenv("CLOUD_SANDBOX_DESYNC_GRACE_S", "240")
    monkeypatch.setenv("CLOUD_SANDBOX_DESYNC_GRACE_MIN_S", "60")
    assert so.desync_grace_min_s() == 60
    assert so.desync_grace_s() == 240
    assert so.desync_grace_s(100) == 100, "窗口更窄时取窗口"
    assert so.desync_grace_s(10) == 60, "窗口小于地板时取地板"


def test_desync_grace_invalid_falls_back(monkeypatch):
    monkeypatch.setenv("CLOUD_SANDBOX_DESYNC_GRACE_S", "abc")
    monkeypatch.setenv("CLOUD_SANDBOX_DESYNC_GRACE_MIN_S", "1.5s")
    assert so.desync_grace_min_s() == 30
    assert so.desync_grace_s() == 120


def test_desync_grace_floor_clamped(monkeypatch):
    monkeypatch.setenv("CLOUD_SANDBOX_DESYNC_GRACE_S", "0")
    assert so.desync_grace_s() == 30, "宽限低于默认地板 → 抬到地板"
    monkeypatch.setenv("CLOUD_SANDBOX_DESYNC_GRACE_MIN_S", "0")
    assert so.desync_grace_min_s() == 1
    assert so.desync_grace_s() == 1


# ── 组 3：devbox 换发限流 / mint 锁 ──────────────────────────────────────────
def test_devbox_reissue_env_override(monkeypatch):
    monkeypatch.setenv("DEVBOX_REISSUE_COOLDOWN_SEC", "5")
    monkeypatch.setenv("DEVBOX_REISSUE_MAX_PER_HOUR", "7")
    monkeypatch.setenv("DEVBOX_REISSUE_STALE_SEC", "8")
    monkeypatch.setenv("DEVBOX_MINT_LOCK_TTL_SEC", "9")
    monkeypatch.setenv("DEVBOX_MINT_LOCK_WAIT_SEC", "10.5")
    assert devbox.reissue_cooldown_s() == 5.0
    assert devbox.reissue_max_per_hour() == 7
    assert devbox.reissue_stale_s() == 8.0
    assert devbox.mint_lock_ttl_s() == 9
    assert devbox.mint_lock_wait_s() == 10.5


def test_devbox_reissue_invalid_falls_back(monkeypatch):
    for name in ("DEVBOX_REISSUE_COOLDOWN_SEC", "DEVBOX_REISSUE_MAX_PER_HOUR",
                 "DEVBOX_REISSUE_STALE_SEC", "DEVBOX_MINT_LOCK_TTL_SEC",
                 "DEVBOX_MINT_LOCK_WAIT_SEC"):
        monkeypatch.setenv(name, "abc")
    assert devbox.reissue_cooldown_s() == 60.0
    assert devbox.reissue_max_per_hour() == 3
    assert devbox.reissue_stale_s() == 120.0
    assert devbox.mint_lock_ttl_s() == 180
    assert devbox.mint_lock_wait_s() == 45.0


def test_devbox_reissue_floor_clamped(monkeypatch):
    for name in ("DEVBOX_REISSUE_COOLDOWN_SEC", "DEVBOX_REISSUE_MAX_PER_HOUR",
                 "DEVBOX_REISSUE_STALE_SEC", "DEVBOX_MINT_LOCK_TTL_SEC",
                 "DEVBOX_MINT_LOCK_WAIT_SEC"):
        monkeypatch.setenv(name, "0")
    assert devbox.reissue_cooldown_s() == 1.0
    assert devbox.reissue_max_per_hour() == 1
    assert devbox.reissue_stale_s() == 1.0
    assert devbox.mint_lock_ttl_s() == 1
    assert devbox.mint_lock_wait_s() == 1.0


# ── 组 4：台账保留期 / 维护节流 ──────────────────────────────────────────────
def test_retention_env_override(monkeypatch):
    monkeypatch.setenv("PROBE_EVENT_RETENTION_DAYS", "7")
    monkeypatch.setenv("SCAN_JOB_RETENTION_DAYS", "14")
    monkeypatch.setenv("WORKER_MAINTENANCE_PURGE_INTERVAL_SEC", "120")
    assert gws.probe_event_retention_days() == 7
    assert gws.scan_job_retention_days() == 14
    assert gws.maintenance_purge_interval_sec() == 120
    monkeypatch.delenv("SCAN_JOB_RETENTION_DAYS")
    assert gws.scan_job_retention_days() == 7, "scan 未配 → 回落 PROBE 口径"


def test_retention_invalid_falls_back(monkeypatch):
    monkeypatch.setenv("PROBE_EVENT_RETENTION_DAYS", "16d")
    monkeypatch.setenv("SCAN_JOB_RETENTION_DAYS", "abc")
    monkeypatch.setenv("WORKER_MAINTENANCE_PURGE_INTERVAL_SEC", "1h")
    assert gws.probe_event_retention_days() == 30
    assert gws.scan_job_retention_days() == 30
    assert gws.maintenance_purge_interval_sec() == 3600


def test_retention_floor_clamped(monkeypatch):
    monkeypatch.setenv("PROBE_EVENT_RETENTION_DAYS", "0")
    monkeypatch.setenv("SCAN_JOB_RETENTION_DAYS", "-3")
    monkeypatch.setenv("WORKER_MAINTENANCE_PURGE_INTERVAL_SEC", "0")
    assert gws.probe_event_retention_days() == 1
    assert gws.scan_job_retention_days() == 1, "0/负数按 1 天收敛，不静默关闭清理"
    assert gws.maintenance_purge_interval_sec() == 60


# ── 组 5：能力陈旧倍数 / 连接新鲜度 ──────────────────────────────────────────
def test_precheck_env_override(monkeypatch):
    monkeypatch.setenv("WORKER_CAPABILITY_STALE_HEARTBEATS", "4")
    monkeypatch.setenv("PROBE_CONNECTION_FRESH_SEC", "900")
    assert ep.capability_stale_heartbeat_multiplier() == 4
    assert ep.connection_fresh_seconds() == 900


def test_precheck_invalid_falls_back(monkeypatch):
    monkeypatch.setenv("WORKER_CAPABILITY_STALE_HEARTBEATS", "two")
    monkeypatch.setenv("PROBE_CONNECTION_FRESH_SEC", "半小时")
    assert ep.capability_stale_heartbeat_multiplier() == 2
    assert ep.connection_fresh_seconds() == 1800


def test_precheck_floor_clamped(monkeypatch):
    monkeypatch.setenv("WORKER_CAPABILITY_STALE_HEARTBEATS", "0")
    monkeypatch.setenv("PROBE_CONNECTION_FRESH_SEC", "0")
    assert ep.capability_stale_heartbeat_multiplier() == 1
    assert ep.connection_fresh_seconds() == 60


# ── 组 6：后台追踪上限 / 模板查询窗口与分块 / 扫描等待退避 / probe 并发 ──────
def test_worker_ops_env_override(monkeypatch):
    monkeypatch.setenv("BACKGROUND_MAX_TRACKED", "64")
    monkeypatch.setenv("TEMPLATE_JOB_LOOKUP_LIMIT", "100")
    monkeypatch.setenv("TEMPLATE_DELETE_CHUNK", "50")
    monkeypatch.setenv("SCAN_WAIT_BACKOFF_FIRST_SEC", "0.5")
    monkeypatch.setenv("SCAN_WAIT_BACKOFF_MAX_SEC", "4")
    monkeypatch.setenv("PROBE_PROVIDER_MAX_CONCURRENCY", "5")
    assert bg.max_tracked() == 64
    assert gwt.template_job_lookup_limit() == 100
    assert gwt.template_delete_chunk() == 50
    assert gwt.scan_wait_backoff_first_sec() == 0.5
    assert gwt.scan_wait_backoff_max_sec() == 4.0
    assert gwp.probe_provider_max_concurrency() == 5


@pytest.mark.parametrize("bad", ["abc", "", "  ", "1.5.0"])
def test_worker_ops_invalid_falls_back(monkeypatch, bad):
    for name in ("BACKGROUND_MAX_TRACKED", "TEMPLATE_JOB_LOOKUP_LIMIT",
                 "TEMPLATE_DELETE_CHUNK", "SCAN_WAIT_BACKOFF_FIRST_SEC",
                 "SCAN_WAIT_BACKOFF_MAX_SEC", "PROBE_PROVIDER_MAX_CONCURRENCY"):
        monkeypatch.setenv(name, bad)
    assert bg.max_tracked() == 256
    assert gwt.template_job_lookup_limit() == 500
    assert gwt.template_delete_chunk() == 500
    assert gwt.scan_wait_backoff_first_sec() == 0.2
    assert gwt.scan_wait_backoff_max_sec() == 1.6
    assert gwp.probe_provider_max_concurrency() == 2


def test_worker_ops_floor_clamped(monkeypatch):
    for name in ("BACKGROUND_MAX_TRACKED", "TEMPLATE_JOB_LOOKUP_LIMIT",
                 "TEMPLATE_DELETE_CHUNK", "PROBE_PROVIDER_MAX_CONCURRENCY"):
        monkeypatch.setenv(name, "0")
    monkeypatch.setenv("SCAN_WAIT_BACKOFF_FIRST_SEC", "0")
    monkeypatch.setenv("SCAN_WAIT_BACKOFF_MAX_SEC", "0")
    assert bg.max_tracked() == 1
    assert gwt.template_job_lookup_limit() == 1
    assert gwt.template_delete_chunk() == 1
    assert gwt.scan_wait_backoff_first_sec() == 0.01
    assert gwt.scan_wait_backoff_max_sec() == 0.01, "封顶不得小于首档"
    assert gwp.probe_provider_max_concurrency() == 1


def test_scan_wait_backoff_cap_never_below_first(monkeypatch):
    monkeypatch.setenv("SCAN_WAIT_BACKOFF_FIRST_SEC", "2.0")
    monkeypatch.setenv("SCAN_WAIT_BACKOFF_MAX_SEC", "0.5")
    assert gwt.scan_wait_backoff_max_sec() == 2.0


# ── 组 7：job 行尝试上限 / 历史回填批大小 ──────────────────────────────────
def test_max_attempts_max_env_override(monkeypatch):
    monkeypatch.setenv("WORKER_JOB_MAX_ATTEMPTS_MAX", "7")
    assert wjc.max_attempts_max() == 7
    assert wjc.max_attempts_value(99) == 7
    assert wjc.max_attempts_value(3) == 3


@pytest.mark.parametrize("bad", ["abc", "", "  ", "2.5"])
def test_max_attempts_max_invalid_falls_back(monkeypatch, bad):
    monkeypatch.setenv("WORKER_JOB_MAX_ATTEMPTS_MAX", bad)
    assert wjc.max_attempts_max() == 20
    assert wjc.max_attempts_value(99) == 20


def test_max_attempts_max_floor_clamped(monkeypatch):
    monkeypatch.setenv("WORKER_JOB_MAX_ATTEMPTS_MAX", "0")
    assert wjc.max_attempts_max() == 1
    assert wjc.max_attempts_value(5) == 1


def test_backfill_batch_size_env_override(monkeypatch):
    monkeypatch.setenv("SANDBOX_ORIGIN_BACKFILL_BATCH", "7")
    assert sob.backfill_batch_size() == 7


def test_backfill_batch_size_invalid_falls_back(monkeypatch):
    monkeypatch.setenv("SANDBOX_ORIGIN_BACKFILL_BATCH", "abc")
    assert sob.backfill_batch_size() == 500


def test_backfill_batch_size_floor_clamped(monkeypatch):
    monkeypatch.setenv("SANDBOX_ORIGIN_BACKFILL_BATCH", "-3")
    assert sob.backfill_batch_size() == 1


# ── 组 8：GitHub GET 重试次数 / 退避基址 ─────────────────────────────────────
def test_github_get_retry_env_override(monkeypatch):
    monkeypatch.setenv("GITHUB_GET_ATTEMPTS", "5")
    monkeypatch.setenv("GITHUB_RETRY_BACKOFF_BASE_SECONDS", "1.5")
    assert rm._github_get_attempts() == 5
    assert rm._github_retry_backoff_base_seconds() == 1.5


@pytest.mark.parametrize("bad", ["abc", "", "  ", "1.5"])
def test_github_get_attempts_invalid_is_unset(monkeypatch, bad):
    monkeypatch.setenv("GITHUB_GET_ATTEMPTS", bad)
    assert rm._github_get_attempts() is None


@pytest.mark.parametrize("bad", ["abc", "", "  ", "nan", "inf", "-1"])
def test_github_retry_backoff_invalid_is_unset(monkeypatch, bad):
    monkeypatch.setenv("GITHUB_RETRY_BACKOFF_BASE_SECONDS", bad)
    assert rm._github_retry_backoff_base_seconds() is None


def test_github_retry_unset_disables_retry_and_backoff(monkeypatch):
    monkeypatch.delenv("GITHUB_GET_ATTEMPTS", raising=False)
    monkeypatch.delenv("GITHUB_RETRY_BACKOFF_BASE_SECONDS", raising=False)
    assert rm._github_get_attempts() is None
    assert rm._github_retry_backoff_base_seconds() is None
    assert rm._github_retry_delay_seconds(1, 3) is None


def test_github_get_retry_zero_or_negative_is_unset(monkeypatch):
    monkeypatch.setenv("GITHUB_GET_ATTEMPTS", "0")
    monkeypatch.setenv("GITHUB_RETRY_BACKOFF_BASE_SECONDS", "-1")
    assert rm._github_get_attempts() is None
    assert rm._github_retry_backoff_base_seconds() is None


def test_ui_config_unset_uses_undecided_placeholders(monkeypatch):
    for name in ("GRAPE_FE_UI_HOVER_CLOSE_DELAY_MS", "GRAPE_FE_UI_DRAG_THRESHOLD_PX",
                 "GRAPE_FE_PAGE_SIZE_DEFAULT", "GRAPE_FE_PAGE_SIZES"):
        monkeypatch.delenv(name, raising=False)
    cfg = ff.ui_config()
    for key in ("hover_close_delay_ms", "drag_threshold_px", "page_size_default", "page_sizes"):
        assert isinstance(cfg[key], str) and cfg[key].startswith("<undecided:")


def test_ui_config_env_override(monkeypatch):
    monkeypatch.setenv("GRAPE_FE_UI_HOVER_CLOSE_DELAY_MS", "250")
    monkeypatch.setenv("GRAPE_FE_UI_DRAG_THRESHOLD_PX", "6")
    monkeypatch.setenv("GRAPE_FE_PAGE_SIZE_DEFAULT", "16")
    monkeypatch.setenv("GRAPE_FE_PAGE_SIZES", "16,32")
    cfg = ff.ui_config()
    assert cfg["hover_close_delay_ms"] == 250
    assert cfg["drag_threshold_px"] == 6
    assert cfg["page_size_default"] == 16
    assert cfg["page_sizes"] == [16, 32]


def test_ui_config_invalid_env_keeps_placeholders(monkeypatch):
    monkeypatch.setenv("GRAPE_FE_UI_HOVER_CLOSE_DELAY_MS", "-1")
    monkeypatch.setenv("GRAPE_FE_UI_DRAG_THRESHOLD_PX", "abc")
    monkeypatch.setenv("GRAPE_FE_PAGE_SIZE_DEFAULT", "0")
    monkeypatch.setenv("GRAPE_FE_PAGE_SIZES", "16,abc")
    cfg = ff.ui_config()
    assert isinstance(cfg["hover_close_delay_ms"], str)
    assert isinstance(cfg["drag_threshold_px"], str)
    assert isinstance(cfg["page_size_default"], str)
    assert isinstance(cfg["page_sizes"], str)
