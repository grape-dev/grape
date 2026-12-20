"""可选 Pyroscope feature 级 profiling 标签（A13 复审整改）。

未配置 ``GRAPE_PYROSCOPE_ENDPOINT`` 或未安装 pyroscope SDK 时全部为 no-op，
零启动开销；配置后 mgmt 进程启动时附着一次，轮换/轮换写入通过
``feature_profile({...})`` 打低基数 feature 标签（feature/operation/domain）。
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


def configure_from_env(default_app: str = "grape-mgmt") -> bool:
    """按 env 初始化 pyroscope agent；失败/未配置只降级不抛错。"""
    global _configured
    if _configured:
        return True
    endpoint = (os.environ.get("GRAPE_PYROSCOPE_ENDPOINT", "") or "").strip()
    if not endpoint:
        return False
    try:
        import pyroscope
        pyroscope.configure(
            application_name=os.environ.get("GRAPE_PYROSCOPE_APP", default_app),
            server_address=endpoint,
            sample_rate=int(os.environ.get(
                "GRAPE_PYROSCOPE_SAMPLE_RATE",
                str(_DEFAULT_PYROSCOPE_SAMPLE_RATE)) or _DEFAULT_PYROSCOPE_SAMPLE_RATE),
        )
        _configured = True
        return True
    except Exception as e:  # pragma: no cover - SDK 缺失/服务端不可达
        log.warning(f"security rotation profiling setup skipped: {e}")
        return False


def feature_profile(labels: dict | None = None):
    """返回 pyroscope.tag_wrapper(labels) 或 no-op 上下文。"""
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
