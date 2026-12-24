from __future__ import annotations

import re

from fastapi import APIRouter, Depends

from src.api.deps import get_current_user_or_api_key
from src.kernel.config import log

router = APIRouter(prefix="/api", tags=["version-gate"])

SERVICES = ("grape-dsh", "grape-kit")

_VERSION_RE = re.compile(r"^\d+(?:\.\d+){0,2}(?:[-+][0-9A-Za-z.\-+]*)?$")


def _meta(key: str) -> str:
    from src.domains.mgmt.user.db import get_meta_value

    try:
        return str(get_meta_value(key) or "").strip()
    except Exception as e:
        log.warning(f"[version-gate] 读取 meta {key} 失败（{e}），该档按不设限处理")
        return ""


def _version_or_empty(key: str) -> str:
    raw = _meta(key)
    if not raw:
        return ""
    if not _VERSION_RE.match(raw):
        log.warning(f"[version-gate] meta {key}={raw!r} 不是合法版本串，按不设限处理")
        return ""
    return raw


@router.get(
    "/version-gate",
    operation_id="version_gate_get",
    summary="Version gate for grape clients",
    description=(
        "Read-only version gate for the two first-party clients (grape-dsh, grape-kit). "
        "Values come from runtime meta (version_gate:<service>:<recommend|required>_min_version) "
        "and take effect on the next request without a redeploy. "
        "Comparison rule for clients: parse the first three numeric segments (1.1.9+track2 -> 1.1.9, 1.1 -> 1.1.0); "
        "installed < required_min_version means the client must upgrade (feature unavailable); "
        "installed < recommend_min_version means an upgrade is suggested (dismissible). "
        "An empty string means no limit for that tier. "
        "Fail-open: missing keys, malformed values or a meta read error return empty strings, never 5xx."
    ),
)
def get_version_gate(user: dict = Depends(get_current_user_or_api_key)) -> dict:

    services = {}
    for svc in SERVICES:
        services[svc] = {
            "recommend_min_version": _version_or_empty(f"version_gate:{svc}:recommend_min_version"),
            "required_min_version": _version_or_empty(f"version_gate:{svc}:required_min_version"),
        }
    return {"services": services}
