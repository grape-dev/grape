"""Issue #7037 D2：写仓动作前的托管凭据完整性前置。

「真正使用凭据」的动作（流水线节点派发、向写仓 Agent 派任务、建场景分支）在**推送凭据**
缺失时必然跑一轮再失败——等待成本高于一次明确拒绝。这里把判定收敛为一处：
``managed_repo_credential_state`` + ``credential_state_fields``（与列表/设置页同一映射），
缺推送凭据即 409 ``REPO_CREDENTIAL_INCOMPLETE`` + 缺失清单 + 修复入口。

判据只认动作实际用到的凭据（``REQUIRED_FOR_WRITE``）。webhook / 验签密钥缺的是「平台
收事件」的能力，不影响写仓；拿全量缺项判会把 webhook 建不出来（GitHub 无仓库管理员 →
admin_required）但推送可用的仓的写路径锁死，属于对既有接口的行为回退。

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

#: 缺项 → 名词短语（进 409 文案的「缺少 …」槽位）。这里只放名词，不要把「缺失/未创建」
#: 写进标签，否则拼出来是「缺少推送凭据缺失」。
_MISSING_LABELS = {
    "webhook": "webhook",
    "webhook_secret": "验签密钥",
    "push_credential": "推送凭据",
}


def _missing_labels(missing) -> str:
    labels = [_MISSING_LABELS.get(str(m), str(m)) for m in (missing or [])]
    return "、".join(labels) if labels else "凭据不完整"


#: 被本守卫拦下的动作只用**推送凭据**（建场景分支、派 coding/sre 任务都是往仓里写）。
#: webhook / 验签密钥是「平台收事件」的能力，缺它们不影响写仓——按全量 ``missing``
#: 判会把「webhook 建不出来（GitHub 无仓库管理员 → admin_required）但推送凭据可用」的
#: 仓的写路径整条锁死，那是既有可用能力的回退。判据与动作实际需要的凭据对齐。
REQUIRED_FOR_WRITE = ("push_credential",)


def repo_credential_incomplete(repo_key: str,
                               needs=REQUIRED_FOR_WRITE) -> "dict | None":
    """返回**阻断该动作**的缺项（及全量缺项），不缺/未托管返 None。

    ``needs`` 是本动作真正要用的凭据集合；默认只含 ``push_credential``。
    """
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
    missing = list(fields.get("missing") or [])
    blocking = [m for m in missing if str(m) in set(needs)]
    if not blocking:
        return None
    out = dict(fields)
    out["blocking"] = blocking          # 阻断本次动作的缺项
    out["missing"] = missing            # 全量缺项（修复清单仍要完整）
    return out


def _is_platform_admin(user) -> bool:
    """平台管理员判定（Issue #7632 A9：只认真管理员身份，不认「通道身份」）。

    ``is_worker_or_api_key``（tk_ 会话令牌 / api_key）是服务凭据，任何持钥者都能自称；
    拿它当管理员会让人用一把自己的 key 换到「凭据不完整仍可写仓」的豁免。
    """
    if not isinstance(user, dict):
        return False
    if bool(user.get("is_platform_admin")):
        return True
    return str(user.get("role") or "") == "admin"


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
    blocking = list(fields.get("blocking") or fields.get("missing") or [])
    missing = list(fields.get("missing") or [])
    raise HTTPException(status_code=409, detail={
        "code": 409,
        "error_code": REPO_CREDENTIAL_INCOMPLETE,
        "message": (f"该仓库托管凭据不完整（缺少{_missing_labels(blocking)}），"
                    f"{action_label or '本次操作'}需要可用的推送凭据。"
                    "请先在设置页「仓库接入」补齐后再试。"),
        "message_key": "settings.host.half_hosted_hint",
        "missing_fields": blocking,      # 阻断本次动作的缺项（前端按它给「补什么」）
        "repo_missing_fields": missing,  # 该仓全量缺项（修复入口用）
        "host_user_login": host_login,
        "repair": {"view": "settings", "section": "repo_access",
                   "repo_key": repo_key},
        "force_allowed": True,
    })
