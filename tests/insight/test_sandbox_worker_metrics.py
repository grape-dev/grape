"""A13：Worker 拉取式管理任务 / Provider 凭据校验指标的导出断言。

覆盖三件事：
1. 指标名真的注册进 observability registry（/metrics 能看到，不依赖业务路径先跑一遍）；
2. 标签口径（job_type/status/platform/reason）低基数、job_id 等不进标签；
3. 抓取时按 DB 快照刷新队列积压/过期租约，排空的 job_type 必须显式归零。
"""
from __future__ import annotations

import pytest
from prometheus_client import CollectorRegistry, generate_latest


@pytest.fixture()
def isolated_metrics(monkeypatch):
    """在独立 registry 上安装 kernel 收集器，teardown 时恢复模块全局绑定。"""
    from src.kernel import sandbox_worker_metrics as metrics

    for name in ("_INSTALL_REGISTRY", "_JOBS", "_CLAIM", "_DURATION", "_QUEUED",
                 "_LEASE_EXPIRED", "_RETRIES", "_DEAD_LETTER", "_PROVIDER_CHECK"):
        monkeypatch.setattr(metrics, name, getattr(metrics, name))
    reg = CollectorRegistry()
    metrics.install(reg)
    return metrics, reg


def test_install_registers_all_worker_job_metrics(isolated_metrics):
    _metrics, reg = isolated_metrics
    text = generate_latest(reg).decode()
    for name in ("grape_sandbox_worker_jobs_total",
                 "grape_sandbox_worker_job_claim_seconds",
                 "grape_sandbox_worker_job_duration_seconds",
                 "grape_sandbox_worker_jobs_queued",
                 "grape_sandbox_worker_jobs_lease_expired",
                 "grape_sandbox_job_retries_total",
                 "grape_sandbox_job_dead_letter_total",
                 "grape_provider_credential_check_total"):
        assert f"# TYPE {name} " in text, name
    # 已知 job_type 预置为 0：队列排空/尚无流量时也能看到序列（而不是 missing）。
    assert 'grape_sandbox_worker_jobs_queued{job_type="scan"} 0.0' in text
    assert 'grape_sandbox_worker_jobs_lease_expired{job_type="probe"} 0.0' in text


def test_job_lifecycle_records_by_job_type_and_status(isolated_metrics):
    metrics, reg = isolated_metrics
    metrics.record_job_event("scan", "enqueued")
    metrics.record_job_event("scan", "enqueued")
    metrics.record_job_event("scan", "claimed")
    metrics.record_job_event("scan", "succeeded")
    metrics.record_job_event("validate_cred", "failed")
    metrics.observe_claim("scan", 0.032)
    metrics.observe_duration("scan", "succeeded", 12.5)
    metrics.record_retry("probe")
    metrics.record_dead_letter("probe")
    text = generate_latest(reg).decode()
    assert 'grape_sandbox_worker_jobs_total{job_type="scan",status="enqueued"} 2.0' in text
    assert 'grape_sandbox_worker_jobs_total{job_type="scan",status="claimed"} 1.0' in text
    assert 'grape_sandbox_worker_jobs_total{job_type="scan",status="succeeded"} 1.0' in text
    assert 'grape_sandbox_worker_jobs_total{job_type="validate_cred",status="failed"} 1.0' in text
    assert 'grape_sandbox_worker_job_claim_seconds_count{job_type="scan"} 1.0' in text
    assert 'grape_sandbox_worker_job_duration_seconds_count{job_type="scan",status="succeeded"} 1.0' in text
    assert 'grape_sandbox_job_retries_total{job_type="probe"} 1.0' in text
    assert 'grape_sandbox_job_dead_letter_total{job_type="probe"} 1.0' in text
    # 高基数值不进标签：没有 job_id / task_id / provider_id 维度。
    for forbidden in ("job_id=", "task_id=", "provider_id="):
        assert forbidden not in text


def test_job_and_platform_labels_are_bounded(isolated_metrics):
    metrics, reg = isolated_metrics
    long_type = "very_long_job_type_name_that_must_be_truncated"
    long_platform = "some-platform-name-that-is-longer-than-thirty-two-chars"
    metrics.record_job_event(long_type, "succeeded")
    metrics.record_provider_check(long_platform, ok=True)
    text = generate_latest(reg).decode()
    assert long_type not in text
    assert long_platform not in text
    assert f'job_type="{long_type[:16]}"' in text
    assert f'platform="{long_platform[:32]}"' in text


def test_provider_check_reason_is_normalized_not_raw_error(isolated_metrics):
    metrics, reg = isolated_metrics
    metrics.record_provider_check("devbox", ok=True)
    metrics.record_provider_check(
        "devbox", ok=False,
        error="POST https://sandbox.example/api failed: 401 Unauthorized for key sk-abc123")
    metrics.record_provider_check(
        "devbox", ok=False, error="read timed out after 30s")
    metrics.record_provider_check("cube", ok=False, reason="config_changed")
    text = generate_latest(reg).decode()
    assert 'grape_provider_credential_check_total{platform="devbox",reason="ok",result="ok"} 1.0' in text
    assert ('grape_provider_credential_check_total{platform="devbox",'
            'reason="auth_rejected",result="fail"} 1.0') in text
    assert ('grape_provider_credential_check_total{platform="devbox",'
            'reason="timeout",result="fail"} 1.0') in text
    assert ('grape_provider_credential_check_total{platform="cube",'
            'reason="config_changed",result="fail"} 1.0') in text
    # 原文（URL / 状态码 / Key 片段）不得进标签。
    assert "sandbox.example" not in text
    assert "sk-abc123" not in text


def test_scrape_refreshes_queue_and_lease_gauges(isolated_metrics, monkeypatch):
    from src.domains.insight.observability import worker_jobs
    from src.domains.mgmt import public as mgmt_public

    metrics, reg = isolated_metrics
    snapshot = [{"job_type": "scan", "queued": 3, "lease_expired": 1},
                {"job_type": "custom_job", "queued": 2, "lease_expired": 0}]
    monkeypatch.setattr(mgmt_public, "sandbox_worker_job_snapshot", lambda: snapshot)

    worker_jobs.collect_sandbox_worker_job_metrics()
    text = generate_latest(reg).decode()
    assert 'grape_sandbox_worker_jobs_queued{job_type="scan"} 3.0' in text
    assert 'grape_sandbox_worker_jobs_lease_expired{job_type="scan"} 1.0' in text
    assert 'grape_sandbox_worker_jobs_queued{job_type="custom_job"} 2.0' in text
    # 上一轮出现过、这一轮已排空的类型必须归零（已知枚举统一清零）。
    assert 'grape_sandbox_worker_jobs_queued{job_type="probe"} 0.0' in text
    assert 'grape_sandbox_worker_jobs_lease_expired{job_type="kill_sandbox"} 0.0' in text


def test_metrics_are_registered_on_observability_registry():
    """注册点断言：observability 的 registry 直接能导出这些指标（真实 /metrics 口径）。"""
    from src.domains.insight import observability

    text = generate_latest(observability.registry).decode()
    for name in ("grape_sandbox_worker_jobs_total",
                 "grape_sandbox_worker_job_claim_seconds",
                 "grape_sandbox_worker_job_duration_seconds",
                 "grape_sandbox_worker_jobs_queued",
                 "grape_sandbox_worker_jobs_lease_expired",
                 "grape_sandbox_job_retries_total",
                 "grape_sandbox_job_dead_letter_total",
                 "grape_provider_credential_check_total"):
        assert f"# TYPE {name} " in text, name
    # A13(a) 回归：node_policy 接线也在同一 registry 上（被删过一次，这里钉住）。
    for name in ("grape_node_policy_untrusted_blocked",
                 "grape_node_policy_deny",
                 "grape_node_policy_shadow_match",
                 "grape_node_policy_tool_denied",
                 "grape_node_policy_error"):
        assert f"# TYPE {name} " in text, name