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
from src.kernel.db_errors import DB_ERRORS
from src.kernel.repo_key import parse_repo_key

HEALTH_VALID = "valid"
HEALTH_EXPIRED = "expired"
HEALTH_DENIED = "denied"
HEALTH_EXPIRING = "expiring_soon"
HEALTH_UNKNOWN = "unknown"

#: 上游 HTTP 状态 → 凭据健康（只认识明确指向凭据的两类）。
_HTTP_TO_HEALTH = {401: HEALTH_EXPIRED, 403: HEALTH_DENIED}

_HOST_STATUS = {HEALTH_EXPIRED: "credential_expired", HEALTH_DENIED: "credential_denied"}

#: 库内 ``bot_token_status`` 的既有词表归一：``invalid`` 是 repo_bot_status 写的
#: 失效记忆，与上游 401 的 ``expired`` 同一件事——两模块共用本映射，避免同一失败
#: 在两条读路径上得出相反结论（既有 invalid 被读成 unknown、新写 denied 被报 ok）。
_BOT_STATUS_ALIAS = {"invalid": HEALTH_EXPIRED}

#: 视为「凭据失效」的库内取值（既有 ``invalid`` 与新写 ``expired``/``denied``）。
BOT_STATUS_INACTIVE = frozenset({HEALTH_EXPIRED, HEALTH_DENIED, "invalid"})

#: 降级可捕获的异常：数据库运行时故障 + 惰性 import 失败（worker 精简包缺依赖）。
#: 编程错误不在内——它们照常冒泡，不会被降级吞掉（CS3-02）。
_FALLBACK_ERRORS = (ImportError, AttributeError, ValueError, TypeError, RuntimeError)


def _public():
    """mgmt 本域 public 原语（模块内唯一入口；public 在函数内反引本模块，不能在
    模块顶层 import，否则形成环）。"""
    from src.domains.mgmt import public as _p

    return _p


def _userdb():
    """mgmt 本域 user.db 原语（同上，惰性取用）。"""
    from src.domains.mgmt.user import db as _db

    return _db


def _record_health_metric(provider: str, health: str) -> None:
    """观测计数（Issue #6677）：指标缺失/异常绝不影响凭据回流。"""
    try:
        from src.kernel.credential_health_metrics import record as _record

        _record(provider, health)
    except _FALLBACK_ERRORS as e:  # pragma: no cover - 指标缺失时降级
        log.debug(f"credential_health: metric record skipped ({provider}/{health}): {e}")


def normalize_bot_status(raw) -> str:
    """把库内 ``bot_token_status`` 归一到本模块词表（``invalid``→``expired``）。

    空值/未知一律返回空串：没有权威结论，调用方不得据此判失效或有效。
    """
    _v = str(raw or "").strip().lower()
    return _BOT_STATUS_ALIAS.get(_v, _v)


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
    try:
        row = _public().repo_credential_target_any(repo_key)
    except DB_ERRORS + _FALLBACK_ERRORS as e:  # pragma: no cover - 降级按未托管
        log.debug(f"credential_health: target lookup failed ({repo_key}): {e}")
        return None
    if not row:
        return None
    return str(row[0] or ""), str(row[1] or "")


def _host_credential_in_use(host_uid: str) -> bool:
    if str(host_uid or "") in ("", "0"):
        return False
    # 路径 B 以托管人凭据为推送凭据。无需再查 repo_has_bot_credential：该判定内部对
    # host_user_id 非空仓库恒返回 False（路径 B 守卫），等价于 host_uid 非空；省掉每仓一次查库。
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
    reason_text = (reason or _REASON.get(health, ""))[:255]

    host_path = _host_credential_in_use(host_uid)
    if host_path:
        _public().set_credential_health_any(host_uid, provider, "pat", health, reason_text, checked_at)
    elif bot_status or _repo_has_bot_credential(repo_key):
        _public().set_repo_bot_token_status_any(repo_key, health)
    else:
        # 既无托管人也无仓库级凭据：不是该仓的推送凭据失败，不制造状态。
        return None

    _project_host_status(repo_key, host_uid if host_path else "", provider,
                         _HOST_STATUS[health], reason_text)
    log.info(f"credential_health: {repo_key} push credential -> {health}")
    _record_health_metric(provider, health)
    return push_credential_health_for_repo(repo_key)


def _project_host_status(repo_key: str, host_uid: str, provider: str, status: str,
                         error: str = "") -> None:
    """把凭据结论投影到仓库状态。

    托管人凭据服务该账号名下的所有仓，投影必须整批同步——只写发生使用的那一个仓，
    兄弟仓会停在旧结论（凭据已恢复、页面仍报失效）。仓库级凭据只影响本仓。
    """
    try:
        db = _userdb()
        # 只接管「无结论」与「已是凭据态」的行：webhook/bot 等更具体的托管诊断
        # 一旦被冲掉，成功自愈后无处恢复。
        _takeover = ("", "credential_expired", "credential_denied")
        if host_uid:
            if status:
                db.set_host_status_for_host_credential(
                    host_uid, provider, status, "rebind", error, only_from=_takeover)
            else:
                db.set_host_status_for_host_credential(
                    host_uid, provider, "", only_from=("credential_expired", "credential_denied"))
            return
        if not db.managed_repo_exists(repo_key):
            return
        if db.get_host_status(repo_key) not in _takeover:
            return
        if status:
            db.set_host_status(repo_key, status, "rebind", error)
        else:
            db.set_host_status(repo_key, "")
    except DB_ERRORS + _FALLBACK_ERRORS as e:  # 状态投影失败不阻断回流主写
        log.warning(f"credential_health: project host_status failed ({repo_key}): {e}")


def _repo_has_bot_credential(repo_key: str) -> bool:
    try:
        return bool(_userdb().repo_has_bot_credential(repo_key))
    except DB_ERRORS + _FALLBACK_ERRORS:  # pragma: no cover - 读失败按无行
        return False


def record_repo_use_success(repo_key: str) -> "dict | None":
    """真实使用成功即自愈：清除该凭据的失效状态并同步名下托管仓。

    只有失效值（``expired``/``denied``/既有 ``invalid``）才需要清除；未知/已 valid
    的写入不影响业务。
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
    pub = _public()

    host_path = _host_credential_in_use(host_uid)
    if host_path:
        row = pub.get_credential_health_any(host_uid, provider, "pat")
        current = str((row or [""])[0] or "").strip().lower()
        if current in (HEALTH_EXPIRED, HEALTH_DENIED, ""):
            pub.set_credential_health_any(host_uid, provider, "pat",
                                          HEALTH_VALID, "", checked_at)
            changed = True
    elif normalize_bot_status(bot_status) in (HEALTH_EXPIRED, HEALTH_DENIED, ""):
        pub.set_repo_bot_token_status_any(repo_key, "")
        changed = True

    _project_host_status(repo_key, host_uid if host_path else "", provider, "")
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
    except _FALLBACK_ERRORS:  # pragma: no cover - 无到期登记按未知
        return ""


def _host_pat_snapshot(host_uid: str, provider: str, cache: "dict | None" = None) -> dict:
    """读托管人 PAT 的健康行与到期登记 ``{health, checked_at, expires_at}``。

    凭据级读取按 ``(托管人, 平台)`` 去重：同一份 PAT 服务多个仓时只读一次，读失败
    按未知（空值），不猜测有效。
    """
    key = (host_uid, provider)
    if cache is not None and key in cache:
        return cache[key]
    snap = {"health": "", "checked_at": "", "expires_at": ""}
    try:
        row = _public().get_credential_health_any(host_uid, provider, "pat")
        if row:
            snap["health"] = str(row[0] or "").strip().lower()
            snap["checked_at"] = str(row[2] or "")
    except DB_ERRORS + _FALLBACK_ERRORS as e:  # 读失败按未知
        log.warning(f"credential_health: read host health failed ({host_uid}/{provider}): {e}")
    try:
        cfg = _userdb().get_credential(host_uid, provider, "pat", read_only=True) or {}
        snap["expires_at"] = str(cfg.get("expires_at") or "")
    except DB_ERRORS + _FALLBACK_ERRORS as e:  # pragma: no cover - 无到期登记
        log.debug(f"credential_health: read host expires_at failed ({host_uid}/{provider}): {e}")
    if cache is not None:
        cache[key] = snap
    return snap


#: 批量投影时把「多仓到期日」一次性读回字典的 cache 键（与 (host_uid, provider) 不冲突）。
_EXPIRY_MAP_KEY = "__expiry_map__"
#: 批量投影时把「多仓推送凭据归属」一次性读回字典的 cache 键。
_TARGETS_MAP_KEY = "__targets_map__"


def _prefetch_targets_map(repo_keys, cache: dict) -> None:
    """批量预取仓库推送凭据归属（分块 IN，替代逐仓 _target；列表页 N+1）。"""
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return
    try:
        cache[_TARGETS_MAP_KEY] = _public().repo_credential_targets_map(keys)
    except DB_ERRORS + _FALLBACK_ERRORS as e:  # pragma: no cover - 预取失败回退逐仓
        log.debug(f"credential_health: targets prefetch skipped: {e}")


def push_credential_health_for_repo(repo_key: str, cache: "dict | None" = None) -> dict:
    """仓库维度推送凭据健康投影（读取路径，零上游调用）。

    返回 ``{push_credential_health, expires_at, checked_at, push_credential_source}``。
    无托管/无推送凭据时全部为空，调用方保持既有 ``has_push``/``is_hosted`` 语义不变。
    ``cache`` 由批量投影传入，同凭据多仓共用一次凭据读取；批量调用还会在其中放
    推送凭据归属与到期日映射，避免逐仓查库。
    """
    out = {"push_credential_health": "", "expires_at": "",
           "checked_at": "", "push_credential_source": ""}
    if not repo_key:
        return out
    tmap = (cache or {}).get(_TARGETS_MAP_KEY)
    if tmap is not None:
        # 批量投影已把归属一次性取回：不在字典里即未托管（与 _target 返回 None 同语义）。
        target = tmap.get(repo_key) if isinstance(tmap, dict) else None
    else:
        target = _target(repo_key)
    if not target:
        return out
    host_uid, bot_status = target
    provider = parse_repo_key(repo_key)[0] or ""

    if _host_credential_in_use(host_uid):
        out["push_credential_source"] = "host_pat"
        snap = _host_pat_snapshot(host_uid, provider, cache)
        health = snap["health"]
        expires_at = snap["expires_at"]
        if health in (HEALTH_VALID, HEALTH_EXPIRED, HEALTH_DENIED):
            out["push_credential_health"] = health
        else:
            out["push_credential_health"] = _expiry_hint(expires_at) or HEALTH_UNKNOWN
        out["expires_at"] = expires_at
        out["checked_at"] = snap["checked_at"]
        _record_health_metric(provider, out["push_credential_health"])
        return out

    # 路径 A：仓库级 bot 凭据（状态沿用 managed_repos.bot_token_status）
    out["push_credential_source"] = "repo_bot"
    status = normalize_bot_status(bot_status)
    if status in (HEALTH_EXPIRED, HEALTH_DENIED, HEALTH_VALID):
        out["push_credential_health"] = status
    else:
        expiry_map = (cache or {}).get(_EXPIRY_MAP_KEY)
        if expiry_map is not None:
            # 已批量预取：字典里没有该键就是「没有到期登记行」，不能再去逐仓查库。
            expires_at = expiry_map.get(repo_key, "")
        else:
            try:
                from src.domains.insight.public import repo_credential_value
                expires_at = str(repo_credential_value(repo_key, "expires_at") or "")
            except DB_ERRORS + _FALLBACK_ERRORS as e:  # pragma: no cover - 无到期登记
                log.debug(f"credential_health: read expires_at failed ({repo_key}): {e}")
                expires_at = ""
        out["expires_at"] = expires_at
        out["push_credential_health"] = _expiry_hint(expires_at) or HEALTH_UNKNOWN
    return out


def _prefetch_expiry_map(repo_keys, cache: dict) -> None:
    """批量预取仓库级凭据的到期日（分块 IN 查询，替代逐仓读；CS4-13）。"""
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return
    try:
        from src.domains.insight.public import repo_credential_values_map
        cache[_EXPIRY_MAP_KEY] = repo_credential_values_map(keys, "expires_at")
    except DB_ERRORS + _FALLBACK_ERRORS as e:  # pragma: no cover - 预取失败回退单读
        log.debug(f"credential_health: expiry prefetch skipped: {e}")


def push_credential_health_bulk(repo_keys) -> dict:
    """批量投影 ``{repo_key: push_credential_health_for_repo}``（列表接口用）。

    推送凭据归属与仓库级到期日先分块批量预取；托管人凭据本身按 ``(托管人, 平台)``
    共读一次，同凭据名下多仓不重复读凭据行。预取失败时回退逐仓读取，单仓失败
    只跳过该仓，不阻断整页列表。
    """
    out: dict = {}
    cache: dict = {}
    _prefetch_targets_map(repo_keys, cache)
    _prefetch_expiry_map(repo_keys, cache)
    for rk in (repo_keys or []):
        if not rk:
            continue
        try:
            out[rk] = push_credential_health_for_repo(rk, cache)
        except DB_ERRORS + _FALLBACK_ERRORS as e:  # 单仓失败不阻断列表
            log.warning(f"credential_health: bulk projection failed ({rk}): {e}")
            out[rk] = {"push_credential_health": "", "expires_at": "",
                       "checked_at": "", "push_credential_source": ""}
    return out
