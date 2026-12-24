"""可选 Pyroscope feature 级 profiling 标签（A13）。

未配置 ``PYROSCOPE_SERVER_ADDRESS``（或旧名 ``GRAPE_PYROSCOPE_ENDPOINT``）或未安装
pyroscope SDK 时全部为 no-op，零启动开销；配置后进程启动时附着一次，业务路径通过
``feature_profile({...})`` 打低基数 feature 标签（feature/operation/domain）。

Worker job 链路用 ``worker_job_profile(provider_id, job_type)``：标签只带
provider_id / job_type（低基数），不带 job_id（高基数会撑爆 Pyroscope 标签维度）。
"""
from __future__ import annotations

import logging
import os
from contextlib import nullcontext

log = logging.getLogger(__name__)

_configured = False
# <undecided: 需高负载 mgmt 进程开启 Pyroscope 后的 CPU 开销与采样密度实测>
# INSUFFICIENT DATA TO VERIFY；默认 100 为全采样，生产开启前应实测后调低。
_DEFAULT_PYROSCOPE_SAMPLE_RATE = 100


def _endpoint() -> str:
    """Pyroscope 服务端地址：标准名优先，兼容历史 ``GRAPE_PYROSCOPE_ENDPOINT``。"""
    return (os.environ.get("PYROSCOPE_SERVER_ADDRESS", "")
            or os.environ.get("GRAPE_PYROSCOPE_ENDPOINT", "") or "").strip()


def profiling_enabled() -> bool:
    """仅当显式配置服务端地址时为 True；未配置不得产生任何副作用。"""
    return bool(_endpoint())


def configure_from_env(default_app: str = "grape-mgmt") -> bool:
    """按 env 初始化 pyroscope agent；失败/未配置只降级不抛错。"""
    global _configured
    if _configured:
        return True
    endpoint = _endpoint()
    if not endpoint:
        return False
    try:
        import pyroscope
        pyroscope.configure(
            application_name=(os.environ.get("PYROSCOPE_APPLICATION_NAME", "")
                              or os.environ.get("GRAPE_PYROSCOPE_APP", "")
                              or default_app),
            server_address=endpoint,
            sample_rate=int(os.environ.get(
                "GRAPE_PYROSCOPE_SAMPLE_RATE",
                str(_DEFAULT_PYROSCOPE_SAMPLE_RATE)) or _DEFAULT_PYROSCOPE_SAMPLE_RATE),
        )
        _configured = True
        return True
    except Exception as e:  # pragma: no cover - SDK 缺失/服务端不可达
        log.warning(f"pyroscope profiling setup skipped: {e}")
        return False


def worker_job_profile(provider_id, job_type, operation: str = "execute"):
    """Worker job 链路的 Pyroscope feature 标签（无配置时 no-op 上下文）。

    标签基数约束：provider_id（Provider 数）与 job_type（枚举）有界；job_id 只进
    Trace span，绝不进 profiling 标签。调用方（cloud_worker）用 with 包住一次 job
    执行，CPU 采样即可按 provider/job_type 归因。
    """
    return feature_profile({
        "feature": "worker_job",
        "operation": operation,
        "provider_id": provider_id,
        "job_type": job_type,
    })


def feature_profile(labels: dict | None = None):
    """返回 pyroscope.tag_wrapper(labels) 或 no-op 上下文。

    未配置 ``PYROSCOPE_SERVER_ADDRESS`` / ``GRAPE_PYROSCOPE_ENDPOINT`` 时直接
    ``nullcontext()``：不 import SDK、不产生任何副作用（平台未部署时的验收口径）。
    """
    if not (_configured or _endpoint()):
        return nullcontext()
    try:
        import pyroscope
        wrapper = getattr(pyroscope, "tag_wrapper", None)
        if wrapper is None:
            return nullcontext()
        clean = {str(k): str(v) for k, v in (labels or {}).items()
                 if v is not None and str(v) != ""}
        if not clean:
            return nullcontext()
        return wrapper(clean)
    except Exception:
        return nullcontext()
