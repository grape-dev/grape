"""Issue #7037 D2：写仓动作前的托管凭据完整性前置。

「真正使用凭据」的动作（流水线节点派发、向写仓 Agent 派任务、建场景分支）在凭据
不完整时必然跑一轮再失败——等待成本高于一次明确拒绝。这里把判定收敛为一处：
``managed_repo_credential_state`` + ``credential_state_fields``（与列表/设置页同一映射），
不完整即 409 ``REPO_CREDENTIAL_INCOMPLETE`` + 缺失清单 + 修复入口。

只读分析类动作不调本模块（读仓不需要推送凭据）；平台管理员可显式传
``allow_incomplete_credentials=True`` 继续，并写审计行——否则临时过期的凭据会把仓库
锁死，管理员也无法推进。该开关刻意不复用派发门禁的 ``force``（语义不同，见
``require_repo_credentials_complete`` 的 docstring）。
"""

from fastapi import HTTPException

from src.kernel.config import log

REPO_CREDENTIAL_INCOMPLETE = "REPO_CREDENTIAL_INCOMPLETE"

#: 会写仓库的 Agent（派任务、推分支、提交代码）。其余角色（vod/issue/qa 的分析与
#: 评审）只在读侧工作，不因缺凭据被拦。
WRITE_REPO_AGENTS = frozenset({"coding", "sre"})

_MISSING_LABELS = {
    "webhook": "webhook 未创建",
    "webhook_secret": "验签密钥缺失",
    "push_credential": "推送凭据缺失",
}


def _missing_labels(missing) -> str:
    labels = [_MISSING_LABELS.get(str(m), str(m)) for m in (missing or [])]
    return "、".join(labels) if labels else "凭据不完整"


def repo_credential_incomplete(repo_key: str) -> "dict | None":
    """返回不完整仓的出参字段（``credential_state_fields``），完整/未托管返 None。"""
    if not repo_key:
        return None
    try:
        from src.domains.mgmt.user.db import (
            credential_state_fields,
            managed_repo_credential_state,
        )
        fields = credential_state_fields(managed_repo_credential_state(repo_key))
    except Exception as e:  # noqa: BLE001 - 判定不可用时放行（不把读库故障变成新死锁）
        log.warning(f"repo credential guard: state lookup failed {repo_key}: {e}")
        return None
    # 判据用全量 missing（含 webhook 未建）；credential_missing 是加门控的兼容字段，
    # 拿它判会把「webhook 都没建」的仓放过守卫。
    return fields if fields.get("missing") else None


def _is_platform_admin(user) -> bool:
    if not isinstance(user, dict):
        return False
    if str(user.get("role") or "") == "admin":
        return True
    try:
        from src.api.deps import is_worker_or_api_key
        return bool(is_worker_or_api_key(user))
    except Exception:  # noqa: BLE001
        return False


def require_repo_credentials_complete(repo_key: str, action_label: str = "",
                                      user=None,
                                      allow_incomplete_credentials: bool = False) -> None:
    """写仓动作前校验；不完整且未显式豁免 → 409。返回 None 表示可继续。

    豁免参数刻意不复用派发门禁的 ``force``（复审 CS5-16）：``force`` 在 A2A 契约里
    表示「越过 downstream_running / duplicate_key / active_dispatch」，只想重派一次
    的调用方不该顺手把写仓凭据守卫也关掉。只有明确的人工动作（管理员在界面上选择
    继续）才传 ``allow_incomplete_credentials=True``，且仍要求平台管理员身份并留审计。
    """
    fields = repo_credential_incomplete(repo_key)
    if not fields:
        return None
    if allow_incomplete_credentials and _is_platform_admin(user):
        try:
            from src.domains.mgmt.auth.audit import log_audit
            log_audit(
                "repo_credential_incomplete_forced",
                user_id=str((user or {}).get("id") or ""),
                operator_id=str((user or {}).get("id") or ""),
                detail={"repo_key": repo_key, "action": action_label,
                        "missing": list(fields.get("missing") or [])})
        except Exception as e:  # noqa: BLE001 - 审计写失败不阻断管理员放行
            log.warning(f"repo credential guard: force audit failed {repo_key}: {e}")
        return None
    from src.domains.mgmt.user.db import get_host_vcs_username
    try:
        host_login = get_host_vcs_username(repo_key) or ""
    except Exception:  # noqa: BLE001
        host_login = ""
    missing = list(fields.get("missing") or [])
    raise HTTPException(status_code=409, detail={
        "code": 409,
        "error_code": REPO_CREDENTIAL_INCOMPLETE,
        "message": (f"该仓库托管凭据不完整（{_missing_labels(missing)}），"
                    f"{action_label or '本次操作'}需要可用的推送凭据。"
                    "请先在设置页「仓库接入」补齐后再试。"),
        "message_key": "settings.host.half_hosted_hint",
        "missing_fields": missing,
        "host_user_login": host_login,
        "repair": {"view": "settings", "section": "repo_access",
                   "repo_key": repo_key},
        "force_allowed": True,
    })
