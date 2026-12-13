"""user_repos 平台绑定判据（Issue #6560）——读写两侧共用的单一事实源。

判据：一条缓存行的 ``repo_key`` 前缀平台 ∉ 用户「有身份或有 PAT」的平台集合
→ 错位/残留行（历史 K4 兜底用他人令牌拉仓写下的缓存、解绑后未清的行）。
**不按「仓 owner 不是本人」判断**——那会误删协作者仓。

严格口径（Issue #6560 H2/H3）：身份/PAT 任一来源扫描失败即抛
``PlatformScanError``。「读不出来」必须与「确实没绑定」区分开，调用方一律按
「状态未知 → 跳过清理」处理；在线自愈（``user_repos`` 写路径）与离线清理脚本
（``scripts/ops/cleanup_user_repo_platform_misalignment.py``）必须消费同一实现，
否则两侧 strict/非 strict 漂移时，一侧会把「扫描失败」当「全平台解绑」删掉有效缓存。
"""
from __future__ import annotations

import logging

log = logging.getLogger(__name__)


class PlatformScanError(RuntimeError):
    """平台扫描失败：绑定状态未知，禁止据此删任何缓存行。"""


def listable_repo_providers() -> set[str]:
    """可列仓平台集合（在册平台卡目录）；目录不可读时抛 ``PlatformScanError``。"""
    try:
        from src.domains.runtime.public import list_vcs_platforms
        return set(list_vcs_platforms())
    except Exception as e:  # noqa: BLE001 - 目录读失败 = 判定前提不可用
        raise PlatformScanError(f"platform directory unavailable: {e}") from e


def declared_platform_providers(user_id) -> frozenset[str]:
    """用户「有身份或有 PAT」且平台支持列仓的平台集合（strict）。

    抛 ``PlatformScanError`` 表示「扫描读不出来」，调用方必须跳过清理，
    不得把返回值当空集使用。
    """
    from src.domains.mgmt.auth.grape_account_db import list_platform_links

    _listable = listable_repo_providers()
    try:
        links = list_platform_links(user_id, strict=True)
    except Exception as e:  # noqa: BLE001 - strict 透传：任一来源失败即视为未知
        raise PlatformScanError(f"identity/pat scan failed: {e}") from e
    return frozenset(
        str(i.get("provider") or "") for i in (links or [])
        if str(i.get("provider") or "") in _listable
    )