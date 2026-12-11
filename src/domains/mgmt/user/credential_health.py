"""托管推送凭据的健康状态（Issue #6677）。

上游 401/403 是「这份凭据还能不能用」的唯一权威证据。本模块把使用现场的失败
写进凭据级状态（``user_credentials.health`` / ``managed_repos.bot_token_status``），
并投影到仓库的托管状态；读取只读库、不做任何上游探测。

状态口径：
- ``expired``：上游 401（令牌过期/被吊销）——权威失效，需要重新绑定；
- ``denied``：上游 403（令牌无权访问该仓）——需要重新授权/加回协作者；
- ``valid``：最近一次真实使用成功（自愈证据）；
- 空 / ``unknown``：没有权威结论，不猜测；
- ``expiring_soon``：仅由登记的到期日推算（提示，不是失效判据）。

429/5xx/超时/网络异常不写状态：未知信号不得把正常凭据翻成失效。
"""
from __future__ import annotations

import time

from src.kernel.config import log
from src.kernel.repo_key import parse_repo_key

HEALTH_VALID = "valid"
HEALTH_EXPIRED = "expired"
HEALTH_DENIED = "denied"
HEALTH_EXPIRING = "expiring_soon"
HEALTH_UNKNOWN = "unknown"

#: 上游 HTTP 状态 → 凭据健康（只认识明确指向凭据的两类）。
_HTTP_TO_HEALTH = {401: HEALTH_EXPIRED, 403: HEALTH_DENIED}

_HOST_STATUS = {HEALTH_EXPIRED: "credential_expired", HEALTH_DENIED: "credential_denied"}

_REASON = {
    HEALTH_EXPIRED: "上游拒绝该凭据（401，令牌过期或被吊销）",
    HEALTH_DENIED: "该凭据无权写入此仓库（403，缺少仓库写权限）",
}


def health_from_http_status(status) -> str:
    """HTTP 401→expired / 403→denied；其余（429/5xx/超时）返回空串=不改状态。"""
    try:
        return _HTTP_TO_HEALTH.get(int(status or 0), "")
    except (TypeError, ValueError):
        return ""


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


def _target(repo_key: str):
    """读托管仓的推送凭据归属；未托管返回 None。"""
    from src.domains.mgmt.public import repo_credential_target_any

    row = repo_credential_target_any(repo_key)
    if not row:
        return None
    return str(row[0] or ""), str(row[1] or "")


def _host_credential_in_use(host_uid: str, repo_key: str) -> bool:
    if str(host_uid or "") in ("", "0"):
        return False
    try:
        from src.domains.mgmt.user.db import repo_has_bot_credential
        # 路径 B 以托管人凭据为推送凭据（路径 A 的仓库级 bot 凭据优先于托管人）。
        return not repo_has_bot_credential(repo_key)
    except Exception:  # noqa: BLE001 - 判定失败按路径 B 处理（host 非空即可）
        return True


def record_repo_use_failure(repo_key: str, http_status, reason: str = "") -> "dict | None":
    """真实使用失败回流：401/403 落凭据状态并投影到仓库；其它状态不改。

    按凭据维度落唯一状态（路径 B → 托管人 PAT；路径 A → 仓库级 bot 凭据），
    再由仓库读出。返回写入后的快照，无法归因/无需变更时返回 None。
    """
    health = health_from_http_status(http_status)
    if not health or not repo_key:
        return None
    target = _target(repo_key)
    if not target:
        return None
    host_uid, bot_status = target
    provider = parse_repo_key(repo_key)[0] or ""
    checked_at = _now()
    _reason = (reason or _REASON.get(health, ""))[:255]

    from src.domains.mgmt.public import (
        set_credential_health_any,
        set_repo_bot_token_status_any,
    )

    if _host_credential_in_use(host_uid, repo_key):
        set_credential_health_any(host_uid, provider, "pat", health, _reason, checked_at)
    elif bot_status or _repo_has_bot_credential(repo_key):
        set_repo_bot_token_status_any(repo_key, health)
    else:
        # 既无托管人也无仓库级凭据：不是该仓的推送凭据失败，不制造状态。
        return None

    try:
        from src.domains.mgmt.user.db import managed_repo_exists, set_host_status
        if managed_repo_exists(repo_key):
            set_host_status(repo_key, _HOST_STATUS[health], "rebind", _reason)
    except Exception as e:  # noqa: BLE001 - 状态投影失败不阻断回流主写
        log.warning(f"credential_health: project host_status failed ({repo_key}): {e}")
    log.info(f"credential_health: {repo_key} push credential -> {health}")
    return push_credential_health_for_repo(repo_key)


def _repo_has_bot_credential(repo_key: str) -> bool:
    try:
        from src.domains.mgmt.user.db import repo_has_bot_credential
        return bool(repo_has_bot_credential(repo_key))
    except Exception:  # noqa: BLE001
        return False


def record_repo_use_success(repo_key: str) -> "dict | None":
    """真实使用成功即自愈：清除该凭据的失效状态并同步名下托管仓。

    只有 ``expired``/``denied`` 才需要清除；未知/已 valid 的写入不影响业务。
    """
    if not repo_key:
        return None
    target = _target(repo_key)
    if not target:
        return None
    host_uid, bot_status = target
    provider = parse_repo_key(repo_key)[0] or ""
    checked_at = _now()
    changed = False

    from src.domains.mgmt.public import (
        get_credential_health_any,
        set_credential_health_any,
        set_repo_bot_token_status_any,
    )

    if _host_credential_in_use(host_uid, repo_key):
        row = get_credential_health_any(host_uid, provider, "pat")
        current = str((row or [""])[0] or "").strip().lower()
        if current in (HEALTH_EXPIRED, HEALTH_DENIED, ""):
            set_credential_health_any(host_uid, provider, "pat",
                                      HEALTH_VALID, "", checked_at)
            changed = True
    elif str(bot_status or "").strip().lower() in (HEALTH_EXPIRED, HEALTH_DENIED, ""):
        set_repo_bot_token_status_any(repo_key, "")
        changed = True

    try:
        from src.domains.mgmt.user.db import get_host_status, set_host_status
        if get_host_status(repo_key) in ("credential_expired", "credential_denied"):
            set_host_status(repo_key, "")
            changed = True
    except Exception as e:  # noqa: BLE001 - 自愈投影失败不影响凭据主写
        log.warning(f"credential_health: clear host_status failed ({repo_key}): {e}")
    if changed:
        log.info(f"credential_health: {repo_key} push credential self-healed")
    return push_credential_health_for_repo(repo_key)


def _expiry_hint(expires_at: str) -> str:
    """登记的到期日只作提示：临期→expiring_soon；已过但无实测→unknown。"""
    try:
        from src.domains.mgmt.user.credential_expiry import (
            STATE_SOON, CredentialExpiry,
        )
        snap = CredentialExpiry.parse(expires_at)
        return HEALTH_EXPIRING if snap.state == STATE_SOON else ""
    except Exception:  # noqa: BLE001
        return ""


def push_credential_health_for_repo(repo_key: str) -> dict:
    """仓库维度推送凭据健康投影（读取路径，零上游调用）。

    返回 ``{push_credential_health, expires_at, checked_at, push_credential_source}``。
    无托管/无推送凭据时全部为空，调用方保持既有 ``has_push``/``is_hosted`` 语义不变。
    """
    out = {"push_credential_health": "", "expires_at": "",
           "checked_at": "", "push_credential_source": ""}
    if not repo_key:
        return out
    target = _target(repo_key)
    if not target:
        return out
    host_uid, bot_status = target
    provider = parse_repo_key(repo_key)[0] or ""

    if _host_credential_in_use(host_uid, repo_key):
        out["push_credential_source"] = "host_pat"
        health = ""
        checked = ""
        expires_at = ""
        try:
            from src.domains.mgmt.public import get_credential_health_any
            row = get_credential_health_any(host_uid, provider, "pat")
            if row:
                health = str(row[0] or "").strip().lower()
                checked = str(row[2] or "")
        except Exception as e:  # noqa: BLE001 - 读失败按未知
            log.warning(f"credential_health: read host health failed ({repo_key}): {e}")
        try:
            from src.domains.mgmt.user.db import get_credential
            cfg = get_credential(host_uid, provider, "pat") or {}
            expires_at = str(cfg.get("expires_at") or "")
        except Exception as e:  # noqa: BLE001
            log.debug(f"credential_health: read host expires_at failed ({repo_key}): {e}")
        if health in (HEALTH_VALID, HEALTH_EXPIRED, HEALTH_DENIED):
            out["push_credential_health"] = health
        else:
            out["push_credential_health"] = _expiry_hint(expires_at) or HEALTH_UNKNOWN
        out["expires_at"] = expires_at
        out["checked_at"] = checked
        return out

    # 路径 A：仓库级 bot 凭据（状态沿用 managed_repos.bot_token_status）
    out["push_credential_source"] = "repo_bot"
    status = str(bot_status or "").strip().lower()
    if status in (HEALTH_EXPIRED, HEALTH_DENIED, HEALTH_VALID):
        out["push_credential_health"] = status
    else:
        try:
            from src.domains.insight.public import repo_credential_value
            expires_at = str(repo_credential_value(repo_key, "expires_at") or "")
        except Exception:  # noqa: BLE001
            expires_at = ""
        out["expires_at"] = expires_at
        out["push_credential_health"] = _expiry_hint(expires_at) or HEALTH_UNKNOWN
    return out


def push_credential_health_bulk(repo_keys) -> dict:
    """批量投影 ``{repo_key: push_credential_health_for_repo}``（列表接口用）。

    逐仓读本地库；路径 B 的托管人凭据按 (user_id, provider) 去重，避免同凭据
    多仓重复读取/解密。
    """
    out: dict = {}
    for rk in (repo_keys or []):
        if not rk:
            continue
        try:
            out[rk] = push_credential_health_for_repo(rk)
        except Exception as e:  # noqa: BLE001 - 单仓失败不阻断列表
            log.warning(f"credential_health: bulk projection failed ({rk}): {e}")
            out[rk] = {"push_credential_health": "", "expires_at": "",
                       "checked_at": "", "push_credential_source": ""}
    return out