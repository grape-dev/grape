"""事件作用域 403 的可判别原因（Issue #7405）。

四个读入口（detail / events / pipeline / status）的 403 都从这里取 reason，
避免各写一份判定而漂移——reason 只增判别字段，不放宽任何既有拒绝。

三分支：

- ``event_scope_denied``：目标仓在本次会话允许集（会话仓 ∪ 场景关联仓）之外，
  但平台侧没有「仓库不可达」的事实。换 token / 补关联仓即可恢复，可重试。
- ``repo_unavailable``：平台仓储凭据已把该仓写入不可达台账（``issue_poll_breaker``
  的 ``vcs_unreachable`` / ``vcs_missing``）。终态，重试无意义。
- ``repo_unbound``：仓库未在平台托管登记（解绑/改名/从未关联）。终态。

判定只读平台侧事实（托管登记 + 仓级台账），不看调用方凭据的可见性：调用方
看不到仓库并不构成「仓库不存在」的事实，写仓级台账的只能是平台仓储凭据
（Issue #6814 铁律）。也不逐请求探测上游——台账与托管登记各自带缓存，
本模块只在缓存缺失时读一次库。
"""
from __future__ import annotations

import threading
import time

from src.kernel.credential_errors import CredentialFailureLayer, auth_failure_fields
from src.kernel.repo_key import split_owner_repo

REASON_EVENT_SCOPE_DENIED = "event_scope_denied"
REASON_REPO_UNAVAILABLE = "repo_unavailable"
REASON_REPO_UNBOUND = "repo_unbound"

REASONS = frozenset({
    REASON_EVENT_SCOPE_DENIED, REASON_REPO_UNAVAILABLE, REASON_REPO_UNBOUND})

ERROR_CODE_EVENT_SCOPE_DENIED = "EVENT_SCOPE_DENIED"
ERROR_CODE_REPO_UNAVAILABLE = "REPO_UNAVAILABLE"
ERROR_CODE_REPO_UNBOUND = "REPO_UNBOUND"

_ERROR_CODES = {
    REASON_EVENT_SCOPE_DENIED: ERROR_CODE_EVENT_SCOPE_DENIED,
    REASON_REPO_UNAVAILABLE: ERROR_CODE_REPO_UNAVAILABLE,
    REASON_REPO_UNBOUND: ERROR_CODE_REPO_UNBOUND,
}

_OWNER_HINTS = {
    REASON_EVENT_SCOPE_DENIED: (
        "目标仓库不在本次会话的允许范围（会话仓与该任务场景的关联仓）内。"
        "确认任务绑定仓库/场景 linked_repos 与目标一致后重新派发。"),
    REASON_REPO_UNAVAILABLE: (
        "平台仓储凭据已确认该仓库不可达（归档/删除/改名/禁用的负缓存期内）。"
        "请恢复仓库可见性或重新绑定实际仓库路径后重试。"),
    REASON_REPO_UNBOUND: (
        "该仓库未在平台托管/关联登记。请先托管/关联该仓库，"
        "或改用 git-repo 直连接口读取。"),
}

#: 托管登记的进程内缓存（与仓级台账同量级的 30s 窗口）：判定在事件循环里逐请求
#: 执行，缓存避免每请求读一次 managed_repos。
_HOSTED_TTL_S = 30.0
_hosted_cache: dict[str, tuple[float, bool]] = {}
_hosted_lock = threading.Lock()

_MESSAGES = {
    REASON_REPO_UNAVAILABLE: "会话 token 无权访问该仓库事件：目标仓库已不可达",
    REASON_REPO_UNBOUND: "会话 token 无权访问该仓库事件：目标仓库未托管",
}


def clear_cache() -> None:
    with _hosted_lock:
        _hosted_cache.clear()


def is_terminal_reason(reason: str) -> bool:
    """该 reason 是否表示「重试也不会成功」的终态（上游不可达 / 未托管）。"""
    return str(reason or "") in (REASON_REPO_UNAVAILABLE, REASON_REPO_UNBOUND)


def repo_of(repo_key: str) -> str:
    """``gitcode:owner/repo`` → 裸 ``owner/repo``（托管登记与归因展示的键）。"""
    owner, repo = split_owner_repo(str(repo_key or ""))
    return f"{owner}/{repo}" if owner and repo else ""


def _unreachable(repo_key: str) -> bool:
    """平台仓储凭据的仓级台账是否已判定该仓不可达（只读，失败按「未判定」）。"""
    try:
        from src.domains.runtime.vcs import issue_poll_breaker as breaker
        return bool(breaker.repo_unreachable(repo_key))
    except Exception:  # noqa: BLE001 - 台账不可用不得把拒绝改成终态
        return False


def _hosted(repo_key: str) -> bool | None:
    """托管登记三态：True/False；判定不出（异常）返回 None，不据此判 repo_unbound。"""
    bare = repo_of(repo_key)
    if not bare:
        return None
    now = time.monotonic()
    with _hosted_lock:
        hit = _hosted_cache.get(bare)
    if hit is not None and now - hit[0] < _HOSTED_TTL_S:
        return hit[1]
    owner, repo = bare.split("/", 1)
    try:
        from src.domains.mgmt.repo_hosting import is_repo_hosted
        hosted = bool(is_repo_hosted(owner, repo))
    except Exception:  # noqa: BLE001 - 等锁超预算/查询异常 = 判定不出
        return None
    with _hosted_lock:
        _hosted_cache[bare] = (now, hosted)
    return hosted


def derive_deny_reason(repo_key: str) -> str:
    """单一派生原语：仓级台账优先（不可达）→ 托管登记（未托管）→ 作用域外。"""
    if _unreachable(repo_key):
        return REASON_REPO_UNAVAILABLE
    if _hosted(repo_key) is False:
        return REASON_REPO_UNBOUND
    return REASON_EVENT_SCOPE_DENIED


def deny_fields(repo_key: str, *, message: str = "") -> dict:
    """403 detail 的判别字段（四入口共用，字段名与 git-repo 层 ``_deny_detail`` 对齐）。"""
    bare = repo_of(repo_key) or str(repo_key or "")
    reason = derive_deny_reason(repo_key)
    _msg = message or _MESSAGES.get(reason) or "会话 token 无权访问该仓库事件"
    detail = {
        "code": 403,
        "reason": reason,
        "error_code": _ERROR_CODES[reason],
        "retryable": not is_terminal_reason(reason),
        "owner_hint": _OWNER_HINTS[reason],
        "repo": bare,
        "message": _msg,
    }
    detail.update(auth_failure_fields(
        403, _msg, layer=CredentialFailureLayer.REPO_SCOPE.value))
    # 终态 reason 的恢复指引必须能真正解决问题：作用域层的「换会话仓/补关联仓」
    # 对「仓库不可达 / 未托管」是无效指引，按 reason 换成对应单一处置。
    if is_terminal_reason(reason):
        detail["recovery"] = _OWNER_HINTS[reason]
    return detail