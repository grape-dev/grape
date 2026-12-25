from __future__ import annotations

import logging
import os
from contextlib import nullcontext

log = logging.getLogger(__name__)

_configured = False
_DEFAULT_PYROSCOPE_SAMPLE_RATE = 100


def _endpoint() -> str:
    return (os.environ.get("PYROSCOPE_SERVER_ADDRESS", "")
            or os.environ.get("GRAPE_PYROSCOPE_ENDPOINT", "") or "").strip()


def profiling_enabled() -> bool:
    return bool(_endpoint())


def configure_from_env(default_app: str = "grape-mgmt") -> bool:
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
    except Exception as e:
        log.warning(f"pyroscope profiling setup skipped: {e}")
        return False


def worker_job_profile(provider_id, job_type, operation: str = "execute"):
    return feature_profile({
        "feature": "worker_job",
        "operation": operation,
        "provider_id": provider_id,
        "job_type": job_type,
    })


def feature_profile(labels: dict | None = None):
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
