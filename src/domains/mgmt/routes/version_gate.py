"""版本更新闸门（只读）：`GET /api/version-gate`

门限真源是运行域 meta（动态：改值即生效、不发版、不重启），键：

    version_gate:grape-dsh:recommend_min_version
    version_gate:grape-dsh:required_min_version
    version_gate:grape-kit:recommend_min_version
    version_gate:grape-kit:required_min_version

值为版本串（如 1.1.9）；空串或键不存在 = 该档不设限。

判定在客户端做（服务端只下发门限，不引入设备/会话状态）：
- 安装版本 < required_min_version → 功能不可用（持续提醒）
- 安装版本 < recommend_min_version → 建议升级（可关闭，约 12h 后再提示）

兜底 fail-open：键缺失/值非法/读 meta 异常 → 空串 + WARNING，不返 5xx。
这是运营开关不是安全边界——读不到就全员「请升级」的代价更大。

方案：my-project-test/grape/arch/plan/2026-12-01-版本更新闸门-方案.md
"""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends

from src.api.deps import get_current_user_or_api_key
from src.kernel.config import log

router = APIRouter(prefix="/api", tags=["version-gate"])

#: 固定下发的服务清单（客户端按 key 取，不必判键是否存在）
SERVICES = ("grape-dsh", "grape-kit")

#: 版本串形态：1 / 1.1 / 1.1.9，允许 -rc1、+track2 这类后缀（比较时客户端只取前三段数字）
_VERSION_RE = re.compile(r"^\d+(?:\.\d+){0,2}(?:[-+][0-9A-Za-z.\-+]*)?$")


def _meta(key: str) -> str:
    """现读 meta（不缓存）：改值即生效。读失败按「不设限」处理。"""
    from src.domains.mgmt.user.db import get_meta_value  # noqa: PLC0415  延迟导入避免循环

    try:
        return str(get_meta_value(key) or "").strip()
    except Exception as e:  # noqa: BLE001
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
    """返回两个客户端的版本门限（固定键，缺值填空串）。"""

    services = {}
    for svc in SERVICES:
        services[svc] = {
            "recommend_min_version": _version_or_empty(f"version_gate:{svc}:recommend_min_version"),
            "required_min_version": _version_or_empty(f"version_gate:{svc}:required_min_version"),
        }
    return {"services": services}