"""一次性 git 凭据券（Issues #4430）：签发 / 校验 / 仓库绑定。

为什么需要这一层
----------------
`GET /api/repos/{owner}/{repo}/git-credential` 过去直接返回上游平台 token，
却在响应里自称「one-shot / short-lived」，`expires_in` 只是响应字段、没有任何
鉴权层校验：客户端拿到的平台 token 是长期有效的，超过 TTL 仍可 push。

要做到「每次换券是新值 + 超 TTL 被鉴权层拒绝」，被返回的值必须由 grape 自己
签发并只在本服务的 Git 代理（`/api/git-proxy/...`）处兑换成上游 token。本模块
就是该券的签发/校验单点：

- 券值 = ``gcred_`` + 随机串，明文只回给调用方一次，落库只有 sha256；
- 行落 ``session_api_tokens``（``kind='git_credential'``），与进程无关，多副本
  代理都能校验；
- 绑仓库（``repo_key``）、身份（``agent_type``/``user_id``）与 TTL（``expires_at``）；
- ``session_key`` 使用独立命名空间（``gitcredential:<原会话键>:<随机>``），不参与
  会话 token 的轮换/续期（否则一次 renew 可能作废仍在用的券，或把 TTL 续长）。

调用方（API 层）只在 `one_shot=true` 且已配置 Git 代理时使用本模块；默认路径
仍返回上游平台 token，其契约文案必须如实说明「TTL 仅为客户端刷新提示」（见
`repos.py::get_repo_git_credential` 的 summary/description）。
"""
from __future__ import annotations

import hashlib
import secrets
import time

from src.kernel.auth_sdk.auth_token import GIT_CREDENTIAL_SESSION_PREFIX
from src.kernel.config import log
from src.kernel.ports import tokens as _tokens

GIT_CREDENTIAL_PREFIX = "gcred_"
GIT_CREDENTIAL_KIND = "git_credential"
#: 券有效期（**秒**）。数值来源：Issue #4430 的 `expires_in=600` 契约口径。
#: 边界语义：`inspect_git_credential` 判 ``expires_at <= now`` 即过期
#: （恰好 600s 视为已过期）；代理在到达上游前拒绝，故是服务端强制的 TTL，
#: 不是客户端刷新提示。调用方（repos.py）只从本常量取值，不得另写一份。
GIT_CREDENTIAL_TTL = 600
#: 券上限（**秒**）。数值来源：Issue #7455 R2 的「TTL 15 分钟或任务结束即失效
#: （取更短者）」——900s 即 15 分钟。签发时 `issue_git_credential` 把调用方传参
#: 夹取到本上限，防止调用方把券续成长期凭据。
GIT_CREDENTIAL_MAX_TTL = 15 * 60

_MISSING = "missing"
_NOT_GRANT = "not_grant"
_UNKNOWN = "unknown"
_EXPIRED = "expired"
_VALID = "valid"


def _sha256(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> int:
    return int(time.time())


def issue_git_credential(*, session_key: str, repo_key: str,
                         agent_type: str = "worker", user_id=None,
                         ttl: int = GIT_CREDENTIAL_TTL) -> str:
    """签发一枚一次性券，返回明文（仅本次响应，不落盘）。失败抛异常，调用方转 503。"""
    if not repo_key:
        raise ValueError("git credential grant requires repo_key")
    token = GIT_CREDENTIAL_PREFIX + secrets.token_urlsafe(32)
    # 独立命名空间：① 不与会话 token 轮换/续期互相影响；② 行查询不冲突。
    # 任务终态吊销按 ``<前缀><原会话键>:`` 批量作废（auth_token.revoke_session_token）。
    ns_key = (f"{GIT_CREDENTIAL_SESSION_PREFIX}{session_key or '-'}:"
              f"{secrets.token_urlsafe(6)}")
    effective_ttl = min(max(1, int(ttl)), GIT_CREDENTIAL_MAX_TTL)
    _tokens.session_token_insert(
        ns_key, repo_key, agent_type or "worker", user_id or 0,
        _sha256(token), _now() + effective_ttl, kind=GIT_CREDENTIAL_KIND,
    )
    return token


def inspect_git_credential(token: str, *, now: int | None = None) -> dict:
    """校验券值。返回 ``{"status": ...}``；valid 时附 ``info``。

    状态：``missing``（未提供）/ ``not_grant``（非本券前缀）/ ``unknown``
    （查无此行：伪造、已清理）/ ``expired``（超过 TTL）/ ``valid``。
    只读，不消费——一次 git push 会发多个 HTTP 请求（info/refs + receive-pack），
    严格「用一次即废」会把正常 push 打断；一次性语义落在**每次换券都是新值**与
    **TTL 由代理强制**两点上。
    """
    if not token:
        return {"status": _MISSING}
    if not token.startswith(GIT_CREDENTIAL_PREFIX):
        return {"status": _NOT_GRANT}
    try:
        row = _tokens.session_token_by_sha(_sha256(token), kind=GIT_CREDENTIAL_KIND)
    except Exception as e:  # noqa: BLE001 - 查库失败按未知券拒绝（fail-closed）
        log.warning(f"git_credential_grant inspect failed: {e}")
        return {"status": _UNKNOWN}
    if not row:
        return {"status": _UNKNOWN}
    _ns = str(row[1] or "")
    _orig = _ns
    if _ns.startswith(GIT_CREDENTIAL_SESSION_PREFIX):
        _orig = _ns[len(GIT_CREDENTIAL_SESSION_PREFIX):].rsplit(":", 1)[0] or _ns
    info = {
        "grant_id": row[0],
        "session_key": row[1],
        "task_session_key": _orig,
        "repo_key": str(row[2] or ""),
        "agent_type": str(row[3] or ""),
        "user_id": row[4],
        "expires_at": int(row[5] or 0),
    }
    if info["expires_at"] <= int(_now() if now is None else now):
        return {"status": _EXPIRED, "info": info}
    return {"status": _VALID, "info": info}


def session_repo_for_grant(session_key: str) -> str:
    """券签发时的原会话仓键；查询失败抛给调用方（不可退回券目标仓）。

    A9：券行只记录签发目标仓（场景关联仓亦可），代理还原原会话仓后，
    ``check_session_capability`` 才能把「关联仓 receive-pack」判成写越权。
    原会话行不存在返回空串（历史 standalone 券），代理保持券绑定仓的既有行为。
    """
    key = str(session_key or "").strip()
    if not key:
        return ""
    return _tokens.session_token_repo_by_session(key) or ""


def verify_git_credential_for_repo(token: str, repo_key: str) -> dict:
    """在 :func:`inspect_git_credential` 之上追加仓库绑定校验。

    券只对签发时的仓库有效（防止在 A 仓换券后拿去 B 仓 push）。
    """
    state = inspect_git_credential(token)
    if state.get("status") != _VALID:
        return state
    from src.kernel.repo_key import same_repo_key

    if not repo_key or not same_repo_key(state["info"]["repo_key"], repo_key):
        return {"status": "repo_mismatch", "info": state.get("info") or {}}
    return state
