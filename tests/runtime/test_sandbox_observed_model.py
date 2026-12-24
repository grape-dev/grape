import inspect
from datetime import datetime, timedelta, timezone


def _iso(delta_sec: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=delta_sec)).isoformat()


def test_freshness_thresholds():
    from src.domains.runtime.public import sandbox_freshness
    assert sandbox_freshness(_iso(-10)) == "fresh"
    assert sandbox_freshness(_iso(-300)) == "stale"
    assert sandbox_freshness(_iso(-1200)) == "unknown"
    assert sandbox_freshness("") == "unknown"
    assert sandbox_freshness("not-a-date") == "unknown"


def test_status_report_has_generation_and_server_worker_identity():
    from src.domains.runtime.routes import runtime
    # 写台账逻辑收敛到 task/probe 共用核心；任务路由自身只剩授权与派生。
    src = (inspect.getsource(runtime.runtime_sandbox_status)
           + inspect.getsource(runtime._apply_sandbox_status_write))
    assert "generation" in src
    assert "observed_at" in src
    assert "worker_id" in src
    assert "credential:" in src
    assert "observed_state=" not in src
    assert "tombstone" not in src


def test_observed_endpoint_and_periodic_loop_exist():
    from src.domains.runtime.routes import runtime
    from src.domains.runtime.engine import cloud_worker
    assert hasattr(runtime, "runtime_sandbox_observed")
    assert hasattr(runtime, "runtime_sandbox_observations")
    assert hasattr(cloud_worker, "_periodic_observe_once")
    assert hasattr(cloud_worker, "_periodic_observe_loop")
