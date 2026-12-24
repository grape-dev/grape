"""DevBox AK/SK 自动换发沙箱凭据（设计 docs/devbox-docs §4.2/4.6）。

链路：读 AK/SK → 探测已有 appkey → 无凭据才经 SDK-HMAC-SHA256 签发 relay API Key → 复用
``settings.create_runtime_credential`` 落库（extra_config 存 relay_key_id/name 供吊销回收）→
Provider 置 pending 并入队 validate_cred；mgmt 不直连管理面，签发后必落地或必回收。

换发：valid 不换发；invalid 才 reissue，且必须先回收旧 Key 再 mint 新 Key（回收失败 → 409
``reissue_requires_revoke``）；同 owner+scope 单流程（进程锁 + meta 状态位，60s 冷却、3 次/
小时上限；三项均 env 可配，见 §10.22.13），mint 失败保留旧凭据与 invalid 态并告警；relay
端点由 admin 配置，用户不可填。
"""
from src.kernel.audit.decorators import audited
import json
import secrets
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from src.api.deps import TOKEN_TYPE_ADMIN, require_jwt_only, require_org_member_or_admin
from src.kernel.config import log
from src.kernel.env_values import env_float, env_int

router = APIRouter(tags=["devbox"])

# 官方管理页路径（清理失败的跳转目标；relay 域下固定路径，测试环境同构）
_KEYS_PAGE_PATH = "/space/devbox/apikey"
# 沙箱管理面默认端点（生产）。测试/自部署环境差异走 admin 配置（meta
# devbox_api_url），未配置回落本常量（同 devbox_relay_url 的 meta 优先模式）。
_DEVBOX_API_URL = "https://devbox.developer.myhuaweicloud.com"


def _devbox_api_url() -> str:
    """管理面端点：admin 配置优先，未配置回落生产常量。"""
    from src.domains.mgmt.user.db import get_meta_value
    return (get_meta_value("devbox_api_url") or "").strip() or _DEVBOX_API_URL


def _relay_base() -> str:
    """admin 配置的 relay 端点（未配置=功能关闭）。"""
    from src.domains.mgmt.user.db import get_meta_value
    base = (get_meta_value("devbox_relay_url") or "").strip()
    if not base:
        raise HTTPException(status_code=404, detail={
            "code": 404, "message": "DevBox 自动接入未开放（管理员未配置平台来源）"})
    return base.rstrip("/")


def _get_ak_sk(user: dict) -> tuple:
    """与 devstage 同源读法：General Settings 的华为云 AK/SK。"""
    from src.domains.mgmt.user import db as user_db
    cred = user_db.get_credential(user["id"], "huawei_cloud") or {}
    ak = (cred.get("ak") or "").strip()
    sk = (cred.get("sk") or "").strip()
    if not ak or not sk:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "未找到 AK/SK，请先在 General Settings 配置"})
    return ak, sk


def _relay_request(method: str, path: str, ak: str, sk: str, body=None) -> dict:
    """AK/SK 签名调 relay（签名复用 devstage_client._build_auth_header，base 换 relay）。

    [接口日志 12-08] 签发/探活/回滚全走此函数；缺日志时限流、签名漂移、超时只能从
    用户 502 倒推。成功/HTTPError/URLError/error_code 四个分支各留一条（方法+相对
    路径+状态/异常类型+耗时；AK/SK/Key 不落日志）。
    """
    import urllib.request
    import urllib.error
    from src.domains.runtime.im.devstage_client import _build_auth_header
    url = _relay_base() + path
    auth, x_sdk_date, body_str = _build_auth_header(method, url, body, ak, sk)
    req = urllib.request.Request(
        url, data=body_str.encode("utf-8") if body_str else None, method=method,
        headers={"Content-Type": "application/json", "X-Sdk-Date": x_sdk_date,
                 "Authorization": auth})
    _t0 = time.monotonic()
    # [未绑定变量修正] _status 必须在 try 前初始化：HTTPError 且响应体可解析为
    # JSON 时，后续 error_code 分支会读它；否则会在 400/502 映射路径抛
    # UnboundLocalError 退化成 500。
    _status = None

    def _elapsed_ms() -> int:
        return int((time.monotonic() - _t0) * 1000)

    try:
        # [五源 rationale] relay 外呼超时 30s：对端为同区云内 relay 网关（华为云
        # devstation），正常 RTT 亚秒级；30s = 建连+TLS 握手+网关排队的最坏和，
        # 超过即判 relay 不可用走 fail 路径，不做更长等待（用户在凭据页同步等待响应）。
        with urllib.request.urlopen(req, timeout=30) as resp:
            _status = getattr(resp, "getcode", lambda: None)()
            raw = json.loads(resp.read().decode("utf-8"))
        log.info(f"devbox relay {method} {path} -> {_status} ({_elapsed_ms()}ms)")
    except urllib.error.HTTPError as e:
        _status = int(e.code)
        try:
            raw = json.loads(e.read().decode("utf-8"))
        except Exception:
            log.warning(f"devbox relay {method} {path} -> HTTP {_status} "
                        f"unparseable body ({_elapsed_ms()}ms)")
            raise _RelayUpstreamError(502, {
                "code": 502, "message": f"DevBox 平台返回异常（HTTP {e.code}），请稍后重试；持续失败请联系管理员"},
                upstream_status=_status)
        log.warning(f"devbox relay {method} {path} -> HTTP {_status} "
                    f"json body ({_elapsed_ms()}ms)")
    except (urllib.error.URLError, TimeoutError) as e:
        log.warning(f"devbox relay {method} {path} failed "
                    f"({type(e).__name__}: {e}) ({_elapsed_ms()}ms)")
        raise _RelayUpstreamError(502, {
            "code": 502, "message": "无法连接 DevBox 平台，请稍后重试；持续失败请联系管理员检查网络/白名单"})
    # relay 包络：error_code 0000 = 成功（与沙箱管理 API 的 error/message 包络不同）
    if raw.get("error_code", "0000") != "0000":
        code, msg = raw.get("error_code", "?"), raw.get("error_msg", "")
        log.warning(f"devbox relay {method} {path} -> error_code={code} "
                    f"({_elapsed_ms()}ms)")
        if code in ("98310005", "HD.97420226"):
            raise _RelayUpstreamError(400, {
                "code": 400, "message": "AK/SK 验证失败，请检查 General Settings 中的配置"},
                upstream_status=_status)
        # [配额适配] 平台对超额不回 HTTP 4xx，而是 200 包络
        # error_code=13002 "API key limit exceeded for this scope"。配额满重试无意义，
        # 唯一出路是去 DevBox 控制台清理 Key，故特判为可行动的 409
        # + reason=credential_quota_exceeded（上限数字不写死，平台配额可调）。
        if code == "13002":
            # console_url 供前端把「DevBox API Key 控制台」渲染成超链接。
            raise _RelayUpstreamError(409, {
                "code": 409, "reason": REASON_CREDENTIAL_QUOTA_EXCEEDED,
                "message": "DevBox API Key 数量已达平台上限，无法自动换发；"
                           "请前往 DevBox API Key 控制台"
                           "删除不再使用的 API Key 后重试",
                "console_url": "https://devstation.connect.huaweicloud.com/space/devbox/apikey"},
                upstream_status=_status)
        raise _RelayUpstreamError(502, {
            "code": 502, "message": f"DevBox 平台返回错误 {code}：{msg}；请稍后重试，持续失败请联系管理员"},
            upstream_status=_status)
    return raw.get("result") or {}


class _RelayUpstreamError(HTTPException):
    """relay 外呼失败的 HTTPException，附带对端 HTTP 状态。

    删除接口要把「404 = 目标已不存在」判成幂等成功；把对端状态放进私有属性，
    避免和本模块保留给「功能未开放」的 404 语义混淆。
    """

    def __init__(self, status_code: int, detail, upstream_status=None):
        super().__init__(status_code=status_code, detail=detail)
        self.upstream_status = int(upstream_status) if upstream_status else None


def _relay_delete_key(ak: str, sk: str, key_id: str) -> bool:
    """删除 relay Key（回收/回滚用）。失败返回 False，不抛——调用方决定语义。

    [动词修复 12-02] 原用 POST → APIGW.0101（API 不存在），实测真动词是
    DELETE /open-api-public/v1/relay/api-keys/{id}（列表端点 GET 同路径核实）。
    [P1-2 幂等] 对端 404 = 这枚 Key 已不存在（上一次删除其实成功了），按成功返回——
    否则「revoke 成功 + mint 失败」后的重试会永远卡在 409 reissue_requires_revoke。
    """
    try:
        _relay_request("DELETE", f"/open-api-public/v1/relay/api-keys/{key_id}", ak, sk)
        return True
    except _RelayUpstreamError as e:
        if e.upstream_status == 404:
            log.info(f"devbox: relay key already absent (id={key_id}), "
                     "treated as deleted (idempotent)")
            return True
        log.warning(f"devbox: relay key delete failed (id={key_id}, "
                    f"upstream={e.upstream_status})")
        return False
    except Exception as e:  # noqa: BLE001 - 删除失败由调用方决定语义
        log.warning(f"devbox: relay key delete failed (id={key_id}): {e}")
        return False


def _mark_relay_key_reclaimed(*, provider_id: str = "", credential_id=0,
                              key_id: str = "") -> bool:
    """[P1-2] 删除成功后立刻把 Provider 档案里的 relay_key_id 清空。

    「Key 已删」必须和档案一致，否则下一次 reissue 会再删一遍（404）、旧实现
    据此判回收失败 → 409 ``reissue_requires_revoke`` 永久堵死重试。这里保留
    ``relay_key_reclaimed_at`` / ``relay_key_reclaimed_id`` 作为「这枚 Key 确实
    回收过」的幂等判据（reissue 据此放行 mint），同时 ``relay_key_name`` 保留给
    人工排障。只清与本次 key_id 一致的行，并发换发已写入新档案时不动。
    返回是否写入。
    """
    from datetime import datetime, timezone
    from src.kernel.session_manager import db, db_lock
    pid = str(provider_id or "").strip()
    cid = int(credential_id or 0)
    if not pid and cid <= 0:
        return False
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        if not pid and cid > 0:
            # 旧列直读改为 mapping 口径：provider_workers 优先，legacy 旧列回退。
            from src.domains.mgmt.provider_credential_ref import (
                provider_binding_for_credential,
            )
            pid, _role = provider_binding_for_credential(c, cid)
        if not pid:
            return False
        c.execute("SELECT id, extra_config FROM grape_t_sandbox_provider_config "
                  "WHERE id=?", (pid,))
        row = c.fetchone()
        if not row:
            return False
        try:
            extra = json.loads(row[1]) if row[1] else {}
        except Exception:  # noqa: BLE001 - 损坏档案按空处理（回收戳仍要落）
            extra = {}
        if not isinstance(extra, dict):
            extra = {}
        cur = str(extra.get("relay_key_id") or "").strip()
        if key_id and cur and cur != str(key_id):
            return False  # 档案已指向另一枚 Key（并发换发），不误清
        extra["relay_key_id"] = ""
        extra["relay_key_reclaimed_id"] = str(key_id or "")
        extra["relay_key_reclaimed_at"] = now
        c.execute("UPDATE grape_t_sandbox_provider_config SET extra_config=?, updated_at=? "
                  "WHERE id=?", (json.dumps(extra, ensure_ascii=False), now, row[0]))
        db.commit()
    return True


def _existing_auto_credential_info(owner_name: str):
    """[12-03 已生成态] owner 名下 active 自动换发凭据 (cid, relay_key_name)。

    与 _existing_auto_credential 同一判据（relay_key_id 档案），多带 API Key 名——
    Key 名是对回 DevBox 平台侧那枚 Key 的线索（吊销回收链有留钥场景，
    留钥时按名去 devstation 手工清理）。无 → (None, '')。
    [P1-2] 回收戳（relay_key_reclaimed_at）也算自动换发凭据：删除成功即清
    relay_key_id，但「每用户限一枚」的闸门不能因此松掉（否则 mint 失败后
    旧行还在、用户却能再生成第二枚）。
    """
    from src.domains.runtime.public import active_sandbox_credential_ids
    ids = active_sandbox_credential_ids(owner_name, "devbox")
    if not ids:
        return None, ""
    for cid in ids:
        # 上限判据与 extra_config 读取共用同一 mapping 口径（mapping-only Provider
        # 旧列=0 时也能命中；不能再按 runtime_credential_id 直查漏掉）。
        extra = _credential_provider_extra(cid)
        if not isinstance(extra, dict):
            continue
        if ((extra.get("relay_key_id") or "").strip()
                or extra.get("relay_key_reclaimed_at")):
            return cid, str(extra.get("relay_key_name") or "")
    return None, ""


def _existing_auto_credential(owner_name: str):
    """owner 名下 active 的自动换发 devbox 沙箱凭据（上限 1 判据）。

    [跨域修复 12-02] runtime_credentials 归 runtime 域：本路由跑在 mgmt 进程，
    旧实现用本进程主库直查（mgmt 库空影表）→ 409 上限闸永不命中
    （实测 zjj 连发三枚、relay Key 配额泄漏）。改走 runtime.public 具名查询。
    [闸门语义修正 12-02] 只限"自动换发"凭据——判据=凭据的 Provider extra_config
    带 relay_key_id 档案；手动填外部 Key 的 devbox 凭据（demo 期 devbox-prod-demo /
    devbox-real 等）不受限，否则老用户永远生成不了自动凭据。
    """
    return _existing_auto_credential_info(owner_name)[0]


# ── DevBox 凭据来源（平台实现层；通用选源在 mgmt.credential_source）────────
# 分层见文档 §10.22.0：通用层（CredentialSourceResolver/CredentialRef/状态机/
# job 契约）只回答「用哪份 credential、允不允许换发」，不含平台 API；
# 本模块提供 DevBox 特有实现：API key 读取、AK/SK + relay 换发、endpoint。
from src.domains.mgmt import credential_source as _cred_src  # noqa: E402

SOURCE_EXISTING_KEY = _cred_src.SOURCE_EXISTING_KEY
SOURCE_AK_SK_EXCHANGE = _cred_src.SOURCE_AK_SK_EXCHANGE
SOURCE_MISSING = _cred_src.SOURCE_MISSING

# DevBox 平台对外稳定错误码（文档 §10.22.0「错误分类」）。
REASON_CREDENTIAL_MISSING = _cred_src.REASON_CREDENTIAL_MISSING
REASON_API_KEY_MISSING = _cred_src.REASON_API_KEY_MISSING
REASON_AKSK_MISSING = "aksk_missing"
REASON_RELAY_UNAVAILABLE = "relay_unavailable"
REASON_PROVIDER_NOT_FOUND = _cred_src.REASON_PROVIDER_NOT_FOUND
# 旧自动换发 Key 回收失败：不能再申请（平台 Key 配额有限），先人工吊销/清理。
REASON_REISSUE_REQUIRES_REVOKE = "reissue_requires_revoke"
# 平台侧 Key 配额已满（relay error_code=13002）：需先清理不再使用的 Key。
REASON_CREDENTIAL_QUOTA_EXCEEDED = "credential_quota_exceeded"
# 同一 owner+scope 已有换发流程在跑（或刚完成处于冷却窗口）。
REASON_REISSUE_IN_PROGRESS = "reissue_in_progress"
# 换发次数超限（冷却窗口/每小时上限）：转人工，不无限刷 relay。
REASON_REISSUE_RATE_LIMITED = "reissue_rate_limited"
# 非 DevBox 平台：重校验入口明确拒绝（通用层不做平台分支，判定在本层）。
REASON_PLATFORM_UNSUPPORTED = "platform_not_supported"
DEVBOX_PLATFORM = "devbox"

# 错误原因码 → 用户/管理员可行动文案（§10.22.0「错误分类」）。
# [P1-8 按 scope 分文案] personal/repo **不提供手工 API key 入口**：
# - api_key_missing / credential_missing 指向「重新生成凭据」（换发入口）或管理员，
# **禁止**引导用户去 General Settings「配置 API Key」（不存在该入口）；
# - 只有 aksk_missing 才指向 General Settings（那里确实有 AK/SK 配置）；
# - relay_unavailable 指向管理员（实例级配置，用户无法处理）。
_MISSING_MESSAGES = {
    REASON_CREDENTIAL_MISSING: "凭据引用已失效，请在凭据卡片重新生成；持续失败请联系管理员",
    REASON_API_KEY_MISSING: "凭据缺少可用的 API key，请在凭据卡片重新生成；持续失败请联系管理员",
    REASON_AKSK_MISSING: "未找到 AK/SK，请先在 General Settings 配置",
    REASON_RELAY_UNAVAILABLE: "DevBox 自动接入未开放或 relay 不可用，请联系管理员",
    REASON_REISSUE_REQUIRES_REVOKE: "旧 DevBox API key 未能回收，无法自动重新申请；"
                                     "请先吊销现有凭据（或到 DevBox 控制台清理旧 key）后重试",
    REASON_CREDENTIAL_QUOTA_EXCEEDED: "DevBox API key 数量已达平台上限，无法自动换发；"
                                      "请前往 DevBox API Key 控制台删除不再使用的 key 后重试",
    REASON_REISSUE_IN_PROGRESS: "换发/校验进行中，请稍候再试",
    REASON_REISSUE_RATE_LIMITED: "自动换发过于频繁，已暂停；请稍后重试或联系管理员",
}

# global（管理员维度的 Provider）专用文案：全局 Provider 永不换发，只由管理员
# 在 Provider 配置里绑定/更换 API key。禁止把用户 AK/SK 提示混进全局路径。
_ADMIN_MESSAGES = {
    REASON_CREDENTIAL_MISSING: "Provider 凭据引用失效；请管理员在 Provider 配置中重新绑定凭据"
                                "（全局 Provider 不自动换发）",
    REASON_API_KEY_MISSING: "Provider 缺少 API key；请管理员在 Provider 配置中重新绑定 API key"
                            "（全局 Provider 不自动换发）",
}


def _missing_message(reason: str, scope: str = "") -> str:
    """原因码 + scope → 可行动文案（global 走管理员口径，其余走用户口径）。"""
    reason = str(reason or "")
    if str(scope or "") == "global" and reason in _ADMIN_MESSAGES:
        return _ADMIN_MESSAGES[reason]
    return _MISSING_MESSAGES.get(reason, "Provider 凭据引用失效，请重新绑定或换发凭据")

# ── 换发限额与幂等（§10.22.0）────────────────────────────────────────────
# 平台每用户/每 scope 只允许一枚自动换发 appkey；换发前必须先回收旧 Key。
# 值 = 60.0；来源：a) 已有业务要求——设计文档 §10.22.0「冷却 60s」；实测状态：未测
#   （连点/并发换发间隔分布待实测）。
# env DEVBOX_REISSUE_COOLDOWN_SEC：空白/非法回落 60；<1 夹紧。
_REISSUE_COOLDOWN_S = 60.0
# 值 = 3；来源：a) 已有业务要求——设计文档 §10.22.0「每 owner+scope 3 次/小时」；
#   实测状态：未测（真实换发频次分布待实测）。
# env DEVBOX_REISSUE_MAX_PER_HOUR：空白/非法回落 3；<1 夹紧。
_REISSUE_MAX_PER_HOUR = 3
# 值 = 120.0；来源：a) 已有业务要求——设计文档 §10.22.0「meta in_progress 120s 租约」；
#   实测状态：未测（进程崩溃后状态位残留时长待实测）。
# env DEVBOX_REISSUE_STALE_SEC：空白/非法回落 120；<1 夹紧。
_REISSUE_STALE_S = 120.0
_REISSUE_LOCK = threading.RLock()  # 进程内串行化（跨进程由 meta 状态位 + 冷却兜底）


def reissue_cooldown_s() -> float:
    """两次换发最小间隔（秒）：env ``DEVBOX_REISSUE_COOLDOWN_SEC``，非法回落 60，<1 夹紧。"""
    return env_float("DEVBOX_REISSUE_COOLDOWN_SEC", _REISSUE_COOLDOWN_S, minimum=1.0)


def reissue_max_per_hour() -> int:
    """每小时自动换发上限：env ``DEVBOX_REISSUE_MAX_PER_HOUR``，非法回落 3，<1 夹紧。"""
    return env_int("DEVBOX_REISSUE_MAX_PER_HOUR", _REISSUE_MAX_PER_HOUR, minimum=1)


def reissue_stale_s() -> float:
    """in_progress 状态位租约（秒）：env ``DEVBOX_REISSUE_STALE_SEC``，非法回落 120，<1 夹紧。"""
    return env_float("DEVBOX_REISSUE_STALE_SEC", _REISSUE_STALE_S, minimum=1.0)


def _reissue_state_key(owner: str, scope: str) -> str:
    return f"devbox_reissue_state:{owner}:{scope or 'user'}"


def _read_reissue_state(owner: str, scope: str) -> dict:
    from src.domains.mgmt.user.db import get_meta_value
    raw = get_meta_value(_reissue_state_key(owner, scope))
    if not raw:
        return {}
    try:
        val = json.loads(raw)
    except Exception:  # noqa: BLE001 - 损坏状态按空处理（冷却闸门仍生效）
        return {}
    return val if isinstance(val, dict) else {}


def _write_reissue_state(owner: str, scope: str, state: dict) -> None:
    from src.domains.mgmt.user.db import set_meta_value
    set_meta_value(_reissue_state_key(owner, scope),
                   json.dumps(state, ensure_ascii=False))


@dataclass
class _ReissueGuardState:
    """换发闸的状态回执：调用方在失败路径置 ``ok=False``。

    [P1-2] 失败（revoke 成功但 mint 失败 / relay 抖动 / aksk 缺失）不得写
    ``last_completed_at``——否则下一次重试会被 60s 冷却按 ``reissue_in_progress``
    堵住，用户以为「永久不能换发」。成功才进入冷却。
    """

    ok: bool = True


@contextmanager
def _reissue_guard(owner: str, scope: str):
    """换发互斥闸：同一 owner+scope 同时只允许一个换发流程。

    退出时写入 last_completed_at（冷却起点）与一次 attempt 时间戳；attempts
    只保留最近 1 小时，超过上限（env ``DEVBOX_REISSUE_MAX_PER_HOUR``，默认 3）
    转人工（409 ``reissue_rate_limited``）。状态位 on 时后续请求返回 409
    ``reissue_in_progress``，不触达 relay。

    yield 一个 :class:`_ReissueGuardState`；失败路径调用方置 ``ok=False``，
    冷却不生效（attempts 仍计入，防无限刷 relay），重试即可继续。
    """
    owner = str(owner or "")
    scope = str(scope or "user")
    now = time.time()
    with _REISSUE_LOCK:
        st = _read_reissue_state(owner, scope)
        started = float(st.get("started_at") or 0)
        if st.get("in_progress") and (now - started) < reissue_stale_s():
            raise HTTPException(status_code=409, detail={
                "code": 409, "reason": REASON_REISSUE_IN_PROGRESS,
                "message": _MISSING_MESSAGES[REASON_REISSUE_IN_PROGRESS]})
        last = float(st.get("last_completed_at") or 0)
        if last and (now - last) < reissue_cooldown_s():
            raise HTTPException(status_code=409, detail={
                "code": 409, "reason": REASON_REISSUE_IN_PROGRESS,
                "message": _MISSING_MESSAGES[REASON_REISSUE_IN_PROGRESS]})
        attempts = [float(t) for t in (st.get("attempts") or [])
                    if now - float(t) < 3600.0]
        if len(attempts) >= reissue_max_per_hour():
            try:
                from src.domains.mgmt.auth.audit import log_audit
                log_audit("devbox_reissue_rate_limited",
                          detail={"owner": owner, "scope": scope,
                                  "attempts": len(attempts)})
            except Exception as _ae:  # noqa: BLE001 - 审计失败不改变限流语义
                log.warning(f"devbox: reissue rate-limit audit failed owner={owner}: {_ae}")
            raise HTTPException(status_code=409, detail={
                "code": 409, "reason": REASON_REISSUE_RATE_LIMITED,
                "message": _MISSING_MESSAGES[REASON_REISSUE_RATE_LIMITED]})
        st.update({"in_progress": True, "started_at": now, "attempts": attempts})
        _write_reissue_state(owner, scope, st)
    port = _ReissueGuardState()
    try:
        yield port
    finally:
        with _REISSUE_LOCK:
            st = _read_reissue_state(owner, scope)
            attempts = [float(t) for t in (st.get("attempts") or [])
                        if time.time() - float(t) < 3600.0]
            attempts.append(time.time())
            _done = {"in_progress": False, "started_at": 0, "attempts": attempts}
            if port.ok:
                _done["last_completed_at"] = time.time()
            elif st.get("last_completed_at"):
                # 失败不制造冷却：保留上一次成功的时间戳（若在冷却窗内仍按冷却算）
                _done["last_completed_at"] = st.get("last_completed_at")
            st.update(_done)
            _write_reissue_state(owner, scope, st)


# ── 首次签发/换发跨进程互斥（P1-1）────────────────────────────────────────
# 分布式锁 TTL（覆盖一次 relay mint 的最坏耗时：30s 外呼 + 落库/入队）。
# 值 = 180；来源：e) 四源未命中（不构成来源）→ <undecided: 见 docs/issue-7754/pending-values.md 对应项的测量方法>（= 本文件 relay 外呼
#   超时 30s × 6，覆盖「回收旧 Key + mint + 落库/入队」三段往返）；实测状态：未测。
# env DEVBOX_MINT_LOCK_TTL_SEC：空白/非法回落 180；<1 夹紧。
_MINT_LOCK_TTL_S = 180
# 竞争等待预算：等待期覆盖「另一请求正在 mint」，拿到锁后复核并复用其产物。
# 值 = 45.0；来源：e) 四源未命中（不构成来源）→ <undecided: 见 docs/issue-7754/pending-values.md 对应项的测量方法>（≥ 单次 mint 最坏 30s
#   × 1.5，避免双倍等待且不让后来者无限排队）；实测状态：未测。
# env DEVBOX_MINT_LOCK_WAIT_SEC：空白/非法回落 45；<1 夹紧。
_MINT_LOCK_WAIT_S = 45.0


def mint_lock_ttl_s() -> int:
    """mint 锁 TTL（秒）：env ``DEVBOX_MINT_LOCK_TTL_SEC``，非法回落 180，<1 夹紧。"""
    return env_int("DEVBOX_MINT_LOCK_TTL_SEC", _MINT_LOCK_TTL_S, minimum=1)


def mint_lock_wait_s() -> float:
    """mint 锁等待预算（秒）：env ``DEVBOX_MINT_LOCK_WAIT_SEC``，非法回落 45，<1 夹紧。"""
    return env_float("DEVBOX_MINT_LOCK_WAIT_SEC", _MINT_LOCK_WAIT_S, minimum=1.0)


def _mint_lock_key(owner: str) -> str:
    """owner 维度（不是 scope 维度）：每用户限一枚自动换发凭据，策略以 owner 为准。"""
    return f"devbox-credential-mint:{str(owner or '').strip()}"


@contextmanager
def _mint_guard(owner: str):
    """create 首次 mint / reissue 的跨进程原子闸（DB 行锁，P1-1）。

    锁落在 runtime 域 ``distributed_locks`` 表（主键即锁名，INSERT 原子）：
    - 两个请求同时首次换发时，只有一个拿到锁并签发；
    - 另一个在预算内等锁，拿到后由调用方先复核「最近 mint」，命中即复用，
      不再签发第二枚（响应丢失重试同一语义）；
    - 等锁超预算 → 409 ``reissue_in_progress``（不重复消耗平台 Key 配额）。

    锁原语本身不可用（极端基础设施降级）时放行并告警：凭据交付不能被协调器
    故障阻断，但必须留痕（此时幂等退化为 DB 复核 + 唯一档案）。
    """
    key = _mint_lock_key(owner)
    release = None
    try:
        from src.kernel.lock import acquire_lock_with_retry, release_lock
        acquired = acquire_lock_with_retry(
            key, ttl=mint_lock_ttl_s(), wait_seconds=mint_lock_wait_s(),
            interval=0.25, jitter_ratio=0.2)
        if not acquired:
            raise HTTPException(status_code=409, detail={
                "code": 409, "reason": REASON_REISSUE_IN_PROGRESS,
                "message": _MISSING_MESSAGES[REASON_REISSUE_IN_PROGRESS]})
        release = release_lock
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 - 协调器故障不阻断交付（日志留痕）
        log.warning(f"devbox: mint lock unavailable for owner={owner!r}, "
                    f"continue without cross-process guard: {e}")
    try:
        yield
    finally:
        if release is not None:
            try:
                release(key)
            except Exception as _re:  # noqa: BLE001 - 释放失败由 TTL 过期兜底
                log.warning(f"devbox: mint lock release failed key={key}: {_re}")


def _recent_auto_credential(owner: str) -> tuple:
    """最近一次已落库的自动换发凭据 (cid, relay_key_name)；无 → (None, '')。

    以 ``_existing_auto_credential`` 的 owner 闸为前置（测试/自定义来源会 patch
    该判据）；锁内复核用它实现「并发/重试复用同一枚，不重复签发」。
    """
    try:
        if not _existing_auto_credential(owner):
            return None, ""
    except Exception as e:  # noqa: BLE001 - 读失败按无凭据处理（锁内仍会复核）
        log.warning(f"devbox: recent credential probe failed owner={owner!r}: {e}")
        return None, ""
    return _existing_auto_credential_info(owner)


def _ak_sk_or_empty(user: dict) -> tuple:
    """读 AK/SK；缺失回 ('','')，不抛（缺失要表达成 aksk_missing，不是异常）。

    复用 :func:`_get_ak_sk` 的同一读法（同源、单一实现）：命中 400「未配置」语义时
    折叠成空值交给本层分类，避免把「没配置」和「relay 没开」混成一个错误。
    """
    try:
        return _get_ak_sk(user)
    except HTTPException:
        return "", ""
    except Exception as e:  # noqa: BLE001 - 配置读失败等价于未配置（明确报 aksk_missing）
        log.warning(f"devbox: AK/SK read failed: {e}")
        return "", ""




def _credential_provider_extra(credential_id) -> dict:
    """凭据对应 Provider 的 extra_config（relay_key_id/name 档案）。

    mapping 优先（provider_workers），旧列 runtime_credential_id 仅回退；
    无关联 Provider / 档案损坏 → {}（调用方按「不是自动换发凭据」处理）。
    """
    cid = int(credential_id or 0)
    if cid <= 0:
        return {}
    from src.domains.mgmt.provider_credential_ref import (
        provider_binding_for_credential,
    )
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        pid, role = provider_binding_for_credential(c, cid)
        if not pid:
            return {}
        # [P0] 只认 primary/legacy 绑定：Provider 档案里的 relay Key 是 primary 签发的。
        # member 凭据（同 Provider 的其他 Worker）若读到这份档案，吊销/换发/
        # invalid-cleanup 就会把别人的 Key 删掉——member 一律按「无 relay 档案」。
        if str(role or "") not in ("primary", "legacy"):
            return {}
        c.execute("SELECT extra_config FROM grape_t_sandbox_provider_config "
                  "WHERE id=?", (pid,))
        row = c.fetchone()
    raw = row[0] if row else None
    if not raw:
        return {}
    try:
        extra = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except Exception:  # noqa: BLE001 - 损坏档案按「无 relay 档案」处理
        return {}
    return extra if isinstance(extra, dict) else {}


def _credential_binding_role(credential_id) -> str:
    """凭据的绑定角色（primary/legacy/member）；无绑定 → ""。

    只读 provider_workers 角色，不读 extra_config：换发/回收前的归属判据
    必须与 ``_credential_provider_extra`` 同一口径（primary/legacy 才拥有 Key）。
    """
    cid = int(credential_id or 0)
    if cid <= 0:
        return ""
    from src.domains.mgmt.provider_credential_ref import provider_binding_for_credential
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        pid, role = provider_binding_for_credential(db.cursor(), cid)
    return str(role or "") if pid else ""


def _validation_status_for_credential(credential_id) -> str:
    """凭据关联 Provider 的最近一次校验结论（valid/invalid/pending/""）。"""
    val = _provider_validation_for_credential(credential_id)
    return str(val.get("validation_status") or "")


def _purge_replaced_credential(credential_id) -> None:
    """回收被替换旧凭据的本地台账（relay Key 已在换发前删除）。

    只删 DB：Provider/模板/绑定 + credential 行。**不再触达 relay**（旧 Key
    已在 reissue 第一步删除；若这里再调删除钩子会重复外呼并可能误报失败）。
    """
    cid = int(credential_id or 0)
    if cid <= 0:
        return
    from src.kernel.session_manager import db, db_lock
    try:
        from src.domains.mgmt.provider_credential_ref import (
            provider_binding_rows_for_credential,
        )
        with db_lock:
            c = db.cursor()
            bindings = provider_binding_rows_for_credential(c, cid)
            pids = []
            for pid, role in bindings:
                # mapping-only primary 与 legacy 单绑定继承旧语义（整 Provider 回收）；
                # member 只解绑本凭据，不能把同 Provider 的其他 Worker 一起删掉。
                if role in ("primary", "legacy"):
                    c.execute("SELECT COUNT(*) FROM grape_t_sandbox_provider_workers "
                              "WHERE provider_id=? AND credential_id<>?", (pid, cid))
                    if int(c.fetchone()[0] or 0) > 0:
                        c.execute("DELETE FROM grape_t_sandbox_provider_workers "
                                  "WHERE provider_id=? AND credential_id=?", (pid, cid))
                        continue
                    pids.append(pid)
                else:
                    c.execute("DELETE FROM grape_t_sandbox_provider_workers "
                              "WHERE provider_id=? AND credential_id=?", (pid, cid))
            for pid in pids:
                c.execute("DELETE FROM grape_t_engine_template_binding WHERE provider_id=?", (pid,))
                c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?", (pid,))
                c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
                c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            db.commit()
        for pid in pids:
            try:
                from src.domains.runtime.public import mark_cloud_sandboxes_orphaned_by_provider
                mark_cloud_sandboxes_orphaned_by_provider(pid)
            except Exception as _e:  # noqa: BLE001 - 台账标注失败不阻断换发
                log.warning(f"devbox: mark sandboxes orphaned failed provider={pid}: {_e}")
    except Exception as e:  # noqa: BLE001 - 本地清理失败不阻断新凭据交付
        log.warning(f"devbox: purge replaced credential rows failed cid={cid}: {e}")
    try:
        from src.domains.runtime.public import purge_runtime_credential
        purge_runtime_credential(str(cid))
    except Exception as e:  # noqa: BLE001
        log.warning(f"devbox: purge replaced credential row failed cid={cid}: {e}")








def _missing_payload(ref) -> tuple:
    """missing_source → (HTTP 状态, body)：原因码稳定，前端按码本地化。

    - credential_missing / api_key_missing：409（凭据引用失效，需重新生成/管理员）
    - aksk_missing：400（用户配置缺失，补 AK/SK 即可）
    - relay_unavailable：404（admin 未开放自动接入，同历史门控语义）
    [P1-8] 文案按 ref.scope 分流：global 只指向管理员在 Provider 重新绑定，
    personal/repo 指向重新生成凭据（api_key_missing 禁止指向「配置 API Key」）。
    """
    reason = str(ref.reason or "")
    _scope = str(getattr(ref, "scope", "") or "")
    if reason == REASON_PROVIDER_NOT_FOUND:
        return 404, {"code": 404, "message": "Provider 不存在", "reason": reason}
    if reason == REASON_PLATFORM_UNSUPPORTED:
        return 400, {"code": 400, "message": "仅支持 DevBox 平台 Provider 重新校验",
                     "reason": reason}
    if reason == REASON_RELAY_UNAVAILABLE:
        return 404, {"code": 404, "message": _missing_message(reason, _scope),
                     "reason": reason}
    if reason == REASON_AKSK_MISSING:
        return 400, {"code": 400, "message": _missing_message(reason, _scope),
                     "reason": reason}
    return 409, {"code": 409,
                 "message": _missing_message(reason, _scope),
                 "reason": reason or REASON_CREDENTIAL_MISSING}


class DevBoxAutoCredBody(BaseModel):
    name: str = ""
    scope: str = "user"
    repo_key: str = ""
    # 沙箱实例并发数上限（grape_t_sandbox_provider_config.max_sandboxes）。缺省 10；
    # 生成时即写 Provider，运行期 pool 按此扩容/回收（min(base, max_sandboxes) 回弹）。
    max_sandboxes: int = 10


@router.get("/api/devbox/credentials/status", operation_id="devbox_credentials_status",
            summary="Check current user's existing auto-provisioned DevBox credential",
            description="Returns whether the current user already holds an active "
                        "auto-provisioned DevBox sandbox credential (one per user), "
                        "plus its id/name/scope for display. No secrets returned. "
                        "The UI uses this to show the existing credential instead "
                        "of the generation form.")
def devbox_credential_status(user: dict = Depends(require_jwt_only)):
    _relay_base()  # 404 门控与 POST 同口径（admin 未配置 relay 时凭据页不可用，此端点防御性兜底）
    owner = user.get("username") or ""
    # 一键安装门：池里有健康安装机才渲染一键安装主按钮，否则维持命令复制形态。
    # 查询失败按不可用降级（门是建议性的，永不抛）。
    from src.domains.mgmt.routes import install as _install_routes
    try:
        pool_ok = _install_routes.install_pool_available()
    except Exception as _pe:  # noqa: BLE001 - 门控建议性
        log.warning(f"devbox: install pool check failed: {_pe}")
        pool_ok = False
    cid, relay_key_name = _quota_guard.existing_info(owner)
    if not cid:
        return {"exists": False, "credential": None,
                "auto_install_available": bool(pool_ok)}
    from src.domains.runtime.public import read_one_any
    name, scope = "", "user"
    try:
        row = read_one_any("runtime_credential_brief_by_id", (cid,))
        if row:
            name, scope = str(row[0] or ""), str(row[1] or "user")
    except Exception as e:
        log.warning(f"devbox: credential brief read failed (id={cid}): {e}")
    _val = _provider_validation_for_credential(cid)
    return {"exists": True, "credential": {
        "id": int(cid), "name": name, "scope": scope,
        "relay_key_name": relay_key_name or "",
        "validation_status": str(_val.get("validation_status") or ""),
        "validation_error": str(_val.get("validation_error") or ""),
        "validation_effective_state": str(_val.get("effective_state") or ""),
        "validation_reason": str(_val.get("reason") or "")},
        "auto_install_available": bool(pool_ok)}


@router.get("/api/devbox/credentials/install-status",
            operation_id="devbox_credentials_install_status",
            summary="Poll the current user's latest auto-install record state",
            description="Second-phase fourth-card polling: after POST /api/devbox/"
                        "credentials queues an install record, the UI polls this "
                        "endpoint for the record's lifecycle state (queued/"
                        "dispatched/succeeded/failed/aborted) plus failure_reason and "
                        "a log_excerpt tail when terminal. Owner-scoped: only the record's own user "
                        "can read it; no secrets returned.")
def devbox_credentials_install_status(user: dict = Depends(require_jwt_only)):
    _relay_base()
    owner = user.get("username") or ""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        # 用户视角最新一条（pending->dispatched->终态；P0 回收的 aborted 也算终态）。
        # 凭据名列不 JOIN runtime_credentials（A11：mgmt 进程在三库拓扑下连的是本域
        # 空影表，JOIN 结果恒空）——取 credential_id 后走 runtime.public 具名读补列，
        # 同 install.py host 列表口径。
        c.execute("SELECT r.id, r.status, r.device_name, r.failure_reason, "
                  "r.log_excerpt, h.name, r.credential_id FROM grape_t_install_records r "
                  "LEFT JOIN grape_t_install_hosts h ON h.id = r.host_id "
                  "WHERE r.owner_name=? ORDER BY r.id DESC LIMIT 1", (owner,))
        row = c.fetchone()
    if not row:
        return {"record": None}
    rid, status, device, reason, excerpt, host, cred_id = row
    cred_name = ""
    if cred_id:
        from src.domains.runtime import public as _rt_pub
        try:
            _brief = _rt_pub.read_one_any("runtime_credential_brief_by_id", (cred_id,))
            cred_name = (_brief[0] if _brief else "") or ""
        except Exception as e:  # noqa: BLE001 - join is display-only
            log.warning(f"devbox: install-status cred join failed (id={cred_id}): {e}")
    _failed = status in ("failed", "aborted")
    # 页面只显示 failure_reason 时，真因（脚本 tail）等于被藏起来；
    # 尾 8 行随记录下发，仅终态失败给，成功不给（省载荷）。
    _log = ""
    if _failed and excerpt:
        _lines = [ln for ln in str(excerpt).splitlines() if ln.strip()]
        _log = "\n".join(_lines[-8:])[:1200]
    return {"record": {"id": str(rid or ""), "status": str(status or ""),
                       "device_name": str(device or ""), "host_name": str(host or ""),
                       "credential_name": str(cred_name or ""),
                       "failure_reason": (str(reason or "") if _failed else ""),
                       "log_excerpt": _log}}


def _provider_row_for_credential(credential_id) -> tuple:
    """凭据 → (provider_id, {status, error})；无关联 Provider 返回 (None, {})。

    P1-4：Provider 归属经唯一解析器确认（provider_workers primary 优先，回退
    runtime_credential_id）——mapping-only Provider 不再查不到校验状态。
    候选来自反向映射（两个历史来源都看），再用解析器正向校验，保证同一口径。
    """
    cid = int(credential_id or 0)
    if cid <= 0:
        return None, {}
    from src.domains.mgmt.provider_credential_ref import resolve_provider_credential_id
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM grape_t_sandbox_provider_config "
                  "WHERE runtime_credential_id=? "
                  "UNION SELECT provider_id FROM grape_t_sandbox_provider_workers "
                  "WHERE credential_id=?", (cid, cid))
        candidates = [str(r[0]) for r in (c.fetchall() or []) if r and r[0]]
        for pid in candidates:
            if resolve_provider_credential_id(pid, cursor=c) != cid:
                continue
            c.execute("SELECT validation_status, validation_error "
                      "FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            row = c.fetchone()
            if row:
                return pid, {"validation_status": str(row[0] or ""),
                             "validation_error": str(row[1] or "")}
    return None, {}


def _provider_validation_for_credential(credential_id) -> dict:
    """凭据的 Provider 校验状态（派生 validating/effective_state），无 → {}。"""
    pid, _row = _provider_row_for_credential(credential_id)
    if not pid:
        return {}
    from src.domains.mgmt.provider_validation import read_states
    return (read_states([pid]) or {}).get(pid) or {}


def _queue_credential_validation(provider_id: str, credential_id: int,
                                 created_by: str = "") -> dict:
    """Provider 置 pending 并入队 validate_cred（Worker-pull 延迟校验）。

    幂等：已有 queued/running 校验 job 时不重复入队（422 只留一条）。
    无在线 Worker 是合法状态：job 保持 queued，返回 queued=True，不直连平台。
    返回 {status, job_id, queued, reason, deduplicated?}。
    """
    pid = str(provider_id or "").strip()
    if not pid:
        return {"status": "", "job_id": "", "queued": False,
                "reason": "provider_registration_failed", "deduplicated": False}
    # 单一实现：pending + 配置指纹 + 旧指纹在途 job 作废 + 同指纹幂等去重。
    from src.domains.mgmt.public import requeue_provider_validation
    _info = requeue_provider_validation(
        pid, int(credential_id or 0), created_by=created_by) or {}
    return {"status": str(_info.get("status") or ""),
            "job_id": str(_info.get("job_id") or ""),
            "queued": bool(_info.get("queued")),
            "reason": str(_info.get("reason") or ""),
            "deduplicated": bool(_info.get("deduplicated"))}


class DevBoxCredentialCreateResponse(BaseModel):
    """POST /api/devbox/credentials 响应（HTTP 200）。

    A14 契约兼容：``templates_detected`` 是过渡期兼容字段——保留但标记
    deprecated，固定返回 0（类型保持 int）（同步探活已改为 Worker validate_cred 异步校验，
    探测结果不再随签发同步返回），**2.4.0 移除**。新调用方读 ``job_id`` /
    ``validation_status``。
    """

    id: int = 0
    token: str = ""
    name: str = ""
    scope: str = ""
    relay_key_name: str = ""
    provider_id: str = ""
    reused: bool = False
    source: str = ""
    validation_status: str = ""
    validation_job_id: str = ""
    job_id: str = Field(
        default="",
        description="异步校验 Worker job id（与 validation_job_id 同值）；200 入队后用于轮询")
    status: str = Field(
        default="queued",
        description="校验任务状态（queued/running/valid/invalid/pending）")
    templates_detected: int = Field(
        default=0,
        deprecated=True,
        description="已废弃，下一版本（2.4.0）移除；过渡期固定返回 0（类型保持 int）。"
                    "原同步探活模板探测结果，现由 Worker validate_cred 异步回报，"
                    "请改读 validation_status / job_id")
    validation: dict = Field(default_factory=dict)
    install: dict = Field(default_factory=dict)


@router.post("/api/devbox/credentials", status_code=200,
             operation_id="devbox_credentials_auto_create",
             response_model=DevBoxCredentialCreateResponse,
             summary="Create DevBox sandbox credential via AK/SK auto-provision",
             description="Resolves the DevBox credential source for the current user: "
             "an already-bound DevBox API key is reused as-is; otherwise the user's "
             "Huawei Cloud AK/SK (from General Settings) is signed against the admin-"
             "configured relay endpoint to mint a new DevBox API key. The credential "
             "is stored with the standard sandbox credential chain (encrypted) and a "
             "validate_cred Worker job is queued. Returns 200 with validation pending (contract-stable): "
             "the control plane never calls the sandbox API. Limit: one auto-"
             "provisioned devbox credential per user; revoke first to regenerate. "
             "Relay keys are rolled back (deleted) if the credential cannot be "
             "stored. Contract: HTTP 200 + additive {job_id, status}; templates_detected "
             "is deprecated, always 0 (int), and removed in 2.4.0 (A14 compat window).")
@audited
def create_devbox_credential(body: DevBoxAutoCredBody,
                             user: dict = Depends(require_jwt_only)):
    _relay_base()  # 404 门控（admin 未配置）：功能关闭语义不变
    owner = user.get("username") or ""

    # 先探测已有 appkey（每用户限一枚）：
    # - valid → 409（不重复生成、零外部调用）；
    # - invalid → 视为不可用，走 reissue（先回收旧 Key 再 mint）；
    # - pending/""（legacy）→ 复用并重新入队探测。
    _quota_guard.ensure_create_allowed(owner)

    # 统一来源解析（§10.22.0「DevBox 凭据来源抽象」）：已有可用 API key 直接复用
    # 并校验；无凭据或旧 key invalid 才 AK/SK 换发。与 revalidate 共用同一解析器。
    ref = _credential_service.resolve(
        user=user, allow_exchange=True,
        exchange_spec={"name": body.name, "scope": body.scope,
                       "repo_key": body.repo_key, "max_sandboxes": body.max_sandboxes})
    if ref.source == SOURCE_MISSING:
        _status, _detail = _missing_payload(ref)
        raise HTTPException(status_code=_status, detail=_detail)

    if ref.source == SOURCE_EXISTING_KEY:
        # 复用既有 key：不签发、不消耗 relay 配额；仍走 pending + validate_cred。
        validation_info = _credential_service.queue_validation(
            provider_id=ref.provider_id, credential_id=ref.credential_id, created_by=owner)
        return {
            "id": int(ref.credential_id or 0), "token": "", "name": "",
            "scope": ref.scope, "relay_key_name": "",
            "provider_id": str(ref.provider_id or ""), "reused": True, "source": ref.source,
            "validation_status": validation_info.get("status") or "",
            "validation_job_id": validation_info.get("job_id") or "",
            "job_id": str(validation_info.get("job_id") or ""),
            "status": str(validation_info.get("status") or "") or "queued",
            "templates_detected": 0,
            "validation": validation_info,
            "install": {"queued": False, "record_id": "", "host_name": "",
                        "reason": "reused_existing_credential"},
        }

    ex = ref.exchange or {}
    # Provider 置 pending + 立即入队 Worker 校验（无 Worker 时保持 queued）。
    # mint 唯一实现已在签发点入队（P1-3，覆盖 attach/改 key 路径），这里优先复用
    # 其结果；缺字段时（自定义 exchange/旧桩）回退再入队一次（幂等去重）。
    validation_info = ex.get("validation") or _credential_service.queue_validation(
        provider_id=str(ref.provider_id or ""),
        credential_id=int(ref.credential_id or 0), created_by=owner)

    # [机器池] 凭据生成后触发自动安装：有健康安装机 → 排一条 pending
    # 安装任务（选机+占位原子）；无/满 → 不排队（凭据保留，用户手动装命令照旧
    # 可用——失败/不可用不牵动凭据生命周期）。排队失败绝不影响凭据本体。
    install_info = {"queued": False, "record_id": "", "host_name": ""}
    try:
        from src.domains.mgmt.routes import install as _install_routes
        if _install_routes.install_pool_available():
            install_info.update(_install_routes._queue_install_record(
                owner_name=owner, credential_id=int(ref.credential_id or 0),
                token=ex.get("token") or ""))
            install_info["queued"] = True
        else:
            install_info["reason"] = "no healthy install host available"
    except HTTPException as _iq:
        install_info["reason"] = str(_iq.detail or "")
    except Exception as _iq_e:  # noqa: BLE001 - 排队失败不影响凭据交付
        log.warning(f"devbox: auto install queue failed: {_iq_e}")
        install_info["reason"] = "auto install queue failed (credential kept)"

    return {
        "id": int(ref.credential_id or 0), "token": ex.get("token") or "",
        "name": ex.get("name") or "", "scope": ex.get("scope") or ref.scope,
        "relay_key_name": ex.get("relay_key_name") or "",
        "provider_id": str(ref.provider_id or ""), "reused": False, "source": ref.source,
        "validation_status": validation_info.get("status") or "",
        "validation_job_id": validation_info.get("job_id") or "",
        "job_id": str(validation_info.get("job_id") or ""),
        "status": str(validation_info.get("status") or "") or "queued",
        "templates_detected": 0,
        "validation": validation_info,
        "install": install_info,
    }


class DevBoxRevalidateBody(BaseModel):
    """重校验入参（可选）：带 provider_id = admin 对指定 Provider 重校验。

    credential_id 可覆盖 body 解析结果（诊断悬空引用时显式指定），缺省用
    Provider 已绑定的 runtime_credential_id。
    """

    provider_id: str = ""
    credential_id: int = 0


@router.post("/api/devbox/credentials/revalidate", status_code=200,
             operation_id="devbox_credentials_revalidate",
             summary="Re-queue DevBox credential validation via a Worker job",
             description="Re-runs the deferred credential validation for the current "
             "user's DevBox credential. Personal/repo credentials are probed first: "
             "valid credentials are kept (409 already_valid), pending ones stay "
             "queued, and invalid/missing ones are re-minted via AK/SK only after "
             "the old relay key is reclaimed (409 reissue_requires_revoke when it "
             "cannot be reclaimed; 400 aksk_missing when no AK/SK is configured). "
             "Optionally, admins may pass provider_id (global path): it only probes "
             "the Provider's already-bound API key and never exchanges credentials. "
             "The control plane never calls the sandbox API: the job stays queued "
             "until a bound Worker claims it. 409 when already valid or validating, "
             "or when the provider's credential reference is broken "
             "(credential_missing / api_key_missing).")
def devbox_revalidate_cred(body: DevBoxRevalidateBody | None = None,
                           user: dict = Depends(require_org_member_or_admin)):
    _body = body or DevBoxRevalidateBody()
    pid = str(_body.provider_id or "").strip()
    if pid:
        return _revalidate_provider(pid, int(_body.credential_id or 0), user)
    return _revalidate_current_user(user)






def devbox_auto_provision_enabled() -> bool:
    """前端门控：admin 配置了 relay 端点才开第四卡。"""
    try:
        _relay_base()
        return True
    except HTTPException:
        return False


def _owner_aks_for_cleanup(credential_id, owner_name: str = ""):
    """凭据 owner 的华为云 AK/SK（回收签名用，与签发同源读法）。

    [跨域修复 12-02] owner_name 反查同样改走 runtime.public（原先直查本进程主库
    的空影表 → owner 恒空 → account id 解析失败 → 回收降级）。
    [次序修复 12-02] 吊销主流程先 purge 凭据行再调本钩子——行删了反查必空，
    owner 由调用方在 purge 之前捕获并显式传入（兜底仍走反查）。
    """
    if not (owner_name or "").strip():
        from src.domains.runtime.public import runtime_credential_owner_name
        owner_name = runtime_credential_owner_name(credential_id)
    from src.domains.mgmt.public import account_id_by_username_first_any
    owner_id = account_id_by_username_first_any(owner_name) or ""
    if not owner_id:
        raise RuntimeError("owner account id unresolved")
    from src.domains.mgmt.user import db as user_db
    cred = user_db.get_credential(owner_id, "huawei_cloud") or {}
    return (cred.get("ak") or "").strip(), (cred.get("sk") or "").strip()


# ── Facade / Service 边界 ─────────────────────────────────────────────
# 路由只做参数/权限/响应编排；下面三个对象承载可复用职责。
# 平台原语仍以模块级私有函数存在（测试/自定义来源可 monkeypatch），
# 方法与模块名一一对应，避免行为漂移。

class CredentialService:
    """凭据解析 / mint / revoke / 校验入队（DevBox 平台实现）。"""

    def mint(self, user: dict, spec: dict,
             ak: str = "", sk: str = "") -> dict:
        """AK/SK → relay 换发一枚 DevBox API Key 并落库（DevBox 换发唯一实现）。

        ``ak/sk`` 由调用方在门控阶段读好传入（缺失已表达为 aksk_missing），未传时回退
        自行读取。签发成功但落库失败 → 尽力删 Key 回滚再抛（防配额泄漏，沿用 12-02
        语义）。Key 明文只在这里出现一次，存进 Provider ``api_key_enc``（加密），
        不返回给调用方。
        """
        spec = dict(spec or {})
        if not ak or not sk:
            ak, sk = _get_ak_sk(user)
        # 命名不带用户名（平台侧 Key 列表不暴露 grape 账号名）：
        # grape-devbox-<14 位时间戳>-<6 位随机 hex>。裸秒级时间戳在同一秒内两个
        # 用户各自换发时会撞上 settings 的凭据名全局唯一校验（400「名称已存在」）；
        # 随机后缀让同秒也各自唯一，同时仍然不含任何账号标识。
        key_name = (f"grape-devbox-{time.strftime('%Y%m%d%H%M%S')}"
                    f"-{secrets.token_hex(3)}")
        result = _relay_request(
            "POST", "/open-api-public/v1/relay/api-key", ak, sk,
            body={"name": key_name, "scope": "devbox"})
        api_key = (result.get("api_key") or "").strip()
        key_id = (result.get("id") or "").strip()
        if not api_key or not key_id:
            raise HTTPException(status_code=502, detail={
                "code": 502, "message": "平台响应异常（缺少 API Key），请稍后重试；持续失败请联系管理员"})

        from .settings import create_runtime_credential, RuntimeCredBody
        extra = {"relay_key_id": key_id, "relay_key_name": key_name}
        # 沙箱实例并发数上限：同 sandbox-providers 面口径钳制 1~20，越界回落 10。
        try:
            _ms = int(spec.get("max_sandboxes", 10))
        except (TypeError, ValueError):
            _ms = 10
        if _ms < 1 or _ms > 20:
            _ms = 10
        try:
            cred = create_runtime_credential(
                RuntimeCredBody(
                    name=(spec.get("name") or "").strip() or key_name,
                    scope=spec.get("scope") or "user",
                    repo_key=spec.get("repo_key") or "",
                    cred_type="sandbox", platform=DEVBOX_PLATFORM,
                    platform_endpoint=_devbox_api_url(),
                    platform_api_key=api_key,
                    max_sandboxes=_ms,
                    platform_extra_config=extra),
                user=user)
        except HTTPException:
            # [CS3-04] 回滚已签发的 relay Key 后原样抛出（400/409 是给用户的最终语义）。
            if not _relay_delete_key(ak, sk, key_id):
                log.warning(f"devbox: orphaned_relay_key name={key_name} id={key_id}")
            raise
        cid = int(cred.get("id") or 0)
        pid = str(cred.get("provider_id") or "")
        # [P1-3 校验闸] 新签发的 Key 在 Worker 验证前不得当 valid：落库即置
        # pending 并入队 validate_cred（无 Worker 时 job 保持 queued）。放在 mint
        # 唯一实现里，create / attach 换发 / 改 key(reissue) 三条路径都不会漏。
        validation_info = _queue_credential_validation(
            provider_id=pid, credential_id=cid,
            created_by=str(user.get("username") or ""))
        return {"credential_id": cid,
                "provider_id": pid,
                "token": cred.get("token") or "",
                "name": cred.get("name") or "",
                "scope": cred.get("scope") or spec.get("scope") or "user",
                "relay_key_name": key_name,
                "validation": validation_info}

    def exchange(self, user: dict, spec: dict, ref) -> "_cred_src.CredentialRef":
        """DevBox 换发桥（注入通用层的 ``exchange_fn``）。

        global scope 禁止换发：通用层保证 provider/global 路径不会走到这里（
        allow_exchange=False），这里再兜一层，避免误用管理员的 AK/SK 给全局 Provider。
        ``ref.credential_id > 0`` 表示「已探测到旧 appkey 但不可用」，走先回收再
        换发的 reissue 路径；否则是首次签发（跨进程互斥 + 锁内复核最近 mint，P1-1）。
        """
        if str(getattr(ref, "scope", "") or "") == "global":
            return _cred_src.CredentialRef(
                provider_id=getattr(ref, "provider_id", ""), scope="global",
                source=_cred_src.SOURCE_MISSING, reason=_cred_src.REASON_API_KEY_MISSING)
        if int(getattr(ref, "credential_id", 0) or 0) > 0:
            return _reissue_devbox_credential(user, dict(spec or {}), ref)
        try:
            _relay_base()
        except HTTPException:
            # relay 是 DevBox 换发渠道：未配置 → 平台层映射成 relay_unavailable。
            return _cred_src.CredentialRef(
                provider_id=getattr(ref, "provider_id", ""),
                source=_cred_src.SOURCE_MISSING, reason=REASON_RELAY_UNAVAILABLE)
        ak, sk = _ak_sk_or_empty(user)
        if not ak or not sk:
            return _cred_src.CredentialRef(
                provider_id=getattr(ref, "provider_id", ""),
                source=_cred_src.SOURCE_MISSING, reason=REASON_AKSK_MISSING)
        owner = str(user.get("username") or "")
        with _mint_guard(owner):
            # [P1-1] 首次签发也必须在锁内复核：并发 create（或响应丢失重试）已有
            # 落库凭据时复用，不签发第二枚 relay Key。
            _cid, _relay_name = _recent_auto_credential(owner)
            if _cid:
                _pid, _ = _provider_row_for_credential(int(_cid))
                return _cred_src.CredentialRef(
                    source=_cred_src.SOURCE_EXISTING_KEY,
                    credential_id=int(_cid),
                    provider_id=str(_pid or ""),
                    provider_platform=DEVBOX_PLATFORM,
                    scope=str(spec.get("scope") or getattr(ref, "scope", "") or "user"),
                    api_key_available=True)
            ex = _exchange_devbox_credential(user, spec, ak=ak, sk=sk)
        return _cred_src.CredentialRef(
            source=_cred_src.SOURCE_AK_SK_EXCHANGE,
            credential_id=int(ex.get("credential_id") or 0),
            provider_id=str(ex.get("provider_id") or ""),
            provider_platform=DEVBOX_PLATFORM,
            scope=str(ex.get("scope") or "user"),
            api_key_available=True,
            exchange=ex)

    def resolve(self, *, provider_id=None, credential_id=0,
                repo_key: str = "", user=None,
                allow_exchange: bool = False,
                exchange_spec: dict | None = None):
        """DevBox 入口：平台门 + 调通用层选源（通用层不含平台分支）。

        Provider 上下文只接受 ``platform='devbox'``；其余平台明确 ``platform_not_supported``
        （Cube 走自己的实现，不复用本入口）。
        """
        pid = str(provider_id or "").strip()
        if pid:
            prow = _cred_src.provider_row(pid)
            if not prow:
                return _cred_src.CredentialRef(
                    provider_id=pid, source=_cred_src.SOURCE_MISSING,
                    reason=REASON_PROVIDER_NOT_FOUND)
            if str(prow.get("platform") or "") != DEVBOX_PLATFORM:
                return _cred_src.CredentialRef(
                    provider_id=pid, provider_platform=str(prow.get("platform") or ""),
                    source=_cred_src.SOURCE_MISSING, reason=REASON_PLATFORM_UNSUPPORTED)
        ref = _cred_src.resolve_credential_source(
            provider_id=pid, credential_id=credential_id, repo_key=repo_key,
            user=user, allow_exchange=allow_exchange,
            exchange_spec=exchange_spec, exchange_fn=_devbox_exchange,
            platform=DEVBOX_PLATFORM)
        # 有 appkey 先探测可用性（Worker list_templates 的最近结论）：
        # - invalid → 视为不可用，personal/repo 自动重新申请（reissue）；
        # - valid / pending / "" → 保留现有 key，不换发（pending 由调用方入队探测）。
        # global（allow_exchange=False）永远只探测，不改走换发。
        if (allow_exchange and ref.source == SOURCE_EXISTING_KEY
                and int(ref.credential_id or 0) > 0
                and str(ref.scope or "") != "global"
                and _validation_status_for_credential(ref.credential_id) == "invalid"):
            return _devbox_exchange(user or {}, dict(exchange_spec or {}), ref)
        return ref

    def revalidate_provider(self, provider_id: str, credential_id: int, user: dict) -> dict:
        """[Provider 维度重校验] admin 用 Provider 已绑定的 API key 重新入队校验。

        不走 AK/SK：校验只消费 API key（全局 Provider 往往只有 key，没有用户 AK/SK）。
        凭据引用失效（悬空/无 key）→ 409 + reason，并把 validation_status 置 invalid
        （不动 enabled，不回收 relay Key，不阻断既有任务）。
        """
        if str(user.get("token_type") or "") != TOKEN_TYPE_ADMIN:
            raise HTTPException(status_code=403, detail={
                "code": 403, "message": "仅管理员可对指定 Provider 发起重新校验"})
        ref = resolve_devbox_credential_source(
            provider_id=provider_id, credential_id=credential_id,
            user=user, allow_exchange=False)
        if ref.source == SOURCE_MISSING:
            if ref.reason in (REASON_CREDENTIAL_MISSING, REASON_API_KEY_MISSING):
                from src.domains.mgmt.provider_validation import (
                    mark_credential_ref_invalid,
                )
                try:
                    mark_credential_ref_invalid(
                        provider_id, _ADMIN_MESSAGES.get(ref.reason, _MISSING_MESSAGES.get(ref.reason, "")),
                        source="revalidate")
                except Exception as e:  # noqa: BLE001 - 状态写失败不改变 409 语义
                    log.warning(f"devbox: credential-ref invalid write failed "
                                f"provider={provider_id}: {e}")
            _status, _detail = _missing_payload(ref)
            if ref.reason in (REASON_CREDENTIAL_MISSING, REASON_API_KEY_MISSING):
                _detail = dict(_detail)
                _detail["message"] = _ADMIN_MESSAGES.get(ref.reason, _detail.get("message", ""))
            raise HTTPException(status_code=_status, detail=_detail)

        from src.domains.mgmt.provider_validation import provider_state
        state = provider_state(provider_id) or {}
        if str(state.get("validation_status") or "") == "valid":
            raise HTTPException(status_code=409, detail={
                "code": 409, "message": "凭据已校验通过，无需重复校验", "reason": "already_valid"})
        if state.get("validation_job_active") or \
                str(state.get("validation_status") or "") == "validating":
            raise HTTPException(status_code=409, detail={
                "code": 409, "message": "校验任务进行中，请稍候", "reason": "validation_in_progress"})
        info = _queue_credential_validation(
            provider_id, int(ref.credential_id or 0),
            created_by=str(user.get("username") or "admin"))
        if not info.get("queued"):
            raise HTTPException(status_code=503, detail={
                "code": 503, "message": "校验任务入队失败，请稍后重试"})
        return {"provider_id": str(provider_id),
                "credential_id": int(ref.credential_id or 0),
                "validation_status": info.get("status") or "pending",
                "validation_job_id": info.get("job_id") or "",
                "source": ref.source, "scope": ref.scope,
                "api_key_available": bool(ref.api_key_available),
                # global 永不换发：上一次结论 invalid 时明确告知管理员处理，不静默自动修。
                "admin_action_required": str(state.get("validation_status") or "") == "invalid",
                "validation": info}

    def revoke(self, credential_id, owner_name: str = "") -> dict | None:
        """吊销链回收钩子：凭据的 Provider extra_config 带 relay_key_id 才回收
        （仅本卡自动换发的 Key；手动手填的外部 Key 不碰）。返回清理结果对象
        （None=无档案不需要回收）。relay 删除失败不阻断本地吊销——调用方把
        本结果附进吊销响应，UI 弹窗指引用户手动清理。

        [次序修复 12-02] 吊销主流程 purge 凭据行先于本钩子：owner 必须由调用方
        在 purge 之前捕获显式传入（兜底仍反查，行存在时可命中）。
        """
        from src.domains.mgmt.provider_credential_ref import (
            provider_binding_for_credential,
        )
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            pid, _role = provider_binding_for_credential(c, credential_id)
            if not pid:
                return None
            # [P0] member 绑定不拥有 relay Key：吊销 member 不得回收 primary 的 Key。
            if str(_role or "") not in ("primary", "legacy"):
                return None
            c.execute(
                "SELECT extra_config FROM grape_t_sandbox_provider_config "
                "WHERE id=?", (pid,))
            row = c.fetchone()
        if not row:
            return None
        try:
            extra = json.loads(row[0]) if row[0] else {}
        except Exception as _e:  # noqa: BLE001 - 损坏档案视作手动凭据不回收，留线索
            log.debug(f"devbox credential extra_config unparsable: {_e}")
            return None
        key_id = (extra.get("relay_key_id") or "").strip()
        if not key_id:
            return None  # 手动凭据：无档案不回收
        name = extra.get("relay_key_name") or key_id
        # 回滚签名用凭据 owner 的 AK/SK（与签发同源）。owner 改密/删配置时回收
        # 降级失败走手动提示——本地吊销不受影响（泄漏半径为零：Key 明文已随行删除）。
        try:
            ak, sk = _owner_aks_for_cleanup(credential_id, owner_name)
        except Exception as e:
            log.warning(f"devbox: relay cleanup AK/SK lookup failed (cred={credential_id}): {e}")
            ak = sk = ""
        ok = bool(ak and sk and _relay_delete_key(ak, sk, key_id))
        if ok:
            # [P1-2] 删除成功立刻清档案（留回收戳）：吊销/回收结论与 DB 档案一致，
            # 后续任何重试不会再「删已删的 Key」而误判失败。
            _mark_relay_key_reclaimed(provider_id=pid, credential_id=credential_id, key_id=key_id)
        else:
            log.warning(f"devbox: orphaned_relay_key name={name} id={key_id}")
        return {
            "status": "ok" if ok else "failed",
            "key_name": name,
            "cleanup_url": _relay_base() + _KEYS_PAGE_PATH,
        }


    def queue_validation(self, provider_id: str, credential_id: int,
                         created_by: str = "") -> dict:
        """Provider 置 pending + 幂等入队 validate_cred（Worker-pull 延迟校验）。"""
        return _queue_credential_validation(
            provider_id=provider_id, credential_id=credential_id,
            created_by=created_by)

    def invalid_cleanup(self, credential_id: int, *, reclaim: bool):
        """provider_validation 的 invalid-cleanup 处理器（平台实现，DevBox 专用）。

        - reclaim=False：只回答「是否还有 relay Key 档案待回收」；
        - reclaim=True：走显式吊销同一条回收链（删除成功即清档案 + 留回收戳）。
        """
        if int(credential_id or 0) <= 0:
            return None
        if not reclaim:
            extra = _credential_provider_extra(credential_id)
            if not str(extra.get("relay_key_id") or "").strip():
                return None
            return {"status": "retained",
                    "key_name": str(extra.get("relay_key_name") or "")}
        return self.revoke(credential_id)


class ReissuePolicy:
    """invalid → revoke → mint 的换发策略（幂等/冷却在 guard 内）。"""

    def reissue(self, user: dict, spec: dict,
                ref) -> "_cred_src.CredentialRef":
        """旧 appkey 不可用（invalid/空 key）时按限额幂等规则重新申请。

        顺序（§10.22.0「换发限额与幂等」，[P1-2] 可重试口径）：
        1. 回收旧 relay Key（404 = 已不存在，按成功；成功立刻清 extra.relay_key_id）；
        2. mint 新 Key/落库 → 失败保留旧凭据（标记 invalid、留回收戳）并告警；
        3. 成功后才清理被替换的旧本地台账。
        失败不写冷却（下一次 reissue 立刻可重试）；跨进程由 ``_mint_guard`` 串行化，
        锁内复核「最近 mint」，并发赢家已换发时直接复用、不重复签发。
        """
        old_cid = int(getattr(ref, "credential_id", 0) or 0)
        owner = str(user.get("username") or "")
        scope = str(spec.get("scope") or getattr(ref, "scope", "") or "user")
        if old_cid <= 0:
            return _cred_src.CredentialRef(
                provider_id=getattr(ref, "provider_id", ""),
                source=_cred_src.SOURCE_MISSING, reason=REASON_CREDENTIAL_MISSING)
        # [P0] member 绑定的凭据不拥有 Provider 的 relay Key（那是 primary 的资产）：
        # 换发第一步就是删旧 Key，绝不能由 member 触发；要求先走显式吊销（人工确认）。
        if _credential_binding_role(old_cid) not in ("", "primary", "legacy"):
            raise HTTPException(status_code=409, detail={
                "code": 409, "reason": REASON_REISSUE_REQUIRES_REVOKE,
                "message": _MISSING_MESSAGES[REASON_REISSUE_REQUIRES_REVOKE]})
        with _reissue_guard(owner, scope) as guard:
            try:
                try:
                    _relay_base()
                except HTTPException:
                    guard.ok = False
                    return _cred_src.CredentialRef(
                        provider_id=getattr(ref, "provider_id", ""),
                        source=_cred_src.SOURCE_MISSING, reason=REASON_RELAY_UNAVAILABLE)
                ak, sk = _ak_sk_or_empty(user)
                if not ak or not sk:
                    guard.ok = False
                    return _cred_src.CredentialRef(
                        provider_id=getattr(ref, "provider_id", ""),
                        source=_cred_src.SOURCE_MISSING, reason=REASON_AKSK_MISSING)
                with _mint_guard(owner):
                    # [P1-1] 锁内复核：并发请求可能已在窗口内完成换发并清掉旧行，
                    # 此时复用赢家产物，绝不第二次 mint（否则同 owner 两枚 Key）。
                    _pid_now, _ = _provider_row_for_credential(old_cid)
                    if not _pid_now:
                        _winner_cid, _ = _recent_auto_credential(owner)
                        if _winner_cid and int(_winner_cid) != old_cid:
                            _wp, _ = _provider_row_for_credential(int(_winner_cid))
                            return _cred_src.CredentialRef(
                                source=_cred_src.SOURCE_EXISTING_KEY,
                                credential_id=int(_winner_cid),
                                provider_id=str(_wp or ""),
                                provider_platform=DEVBOX_PLATFORM,
                                scope=scope, api_key_available=True)
                    old_pid = str(_pid_now or getattr(ref, "provider_id", "") or "")
                    extra = _credential_provider_extra(old_cid)
                    key_id = str(extra.get("relay_key_id") or "").strip()
                    _reclaimed = bool(extra.get("relay_key_reclaimed_at"))
                    if key_id:
                        if not _relay_delete_key(ak, sk, key_id):
                            raise HTTPException(status_code=409, detail={
                                "code": 409, "reason": REASON_REISSUE_REQUIRES_REVOKE,
                                "message": _MISSING_MESSAGES[REASON_REISSUE_REQUIRES_REVOKE]})
                        # [P1-2] 删除成功立刻清档案：否则下一轮重试会把「已删」再删一次并判失败
                        # → 409 永久堵死。
                        _mark_relay_key_reclaimed(provider_id=old_pid,
                                                  credential_id=old_cid, key_id=key_id)
                    elif not _reclaimed:
                        # 无 relay 档案且无回收戳 = 手工/外部 Key，不能替用户回收
                        # → 必须先人工吊销（有回收戳 = 自动签发的旧 Key 已确认删除）。
                        raise HTTPException(status_code=409, detail={
                            "code": 409, "reason": REASON_REISSUE_REQUIRES_REVOKE,
                            "message": _MISSING_MESSAGES[REASON_REISSUE_REQUIRES_REVOKE]})
                    try:
                        ex = _exchange_devbox_credential(user, spec, ak=ak, sk=sk)
                    except HTTPException as e:
                        # revoke 成功但 mint 失败：旧凭据保留（其 Key 已删，不可用），
                        # 明确置 invalid + 告警；回收戳已落库 → 下一次 reissue 直接
                        # mint，不再要求「先吊销」。
                        _err = f"reissue failed: {getattr(e, 'detail', e)}"[:512]
                        try:
                            from src.domains.mgmt.provider_validation import mark_credential_ref_invalid
                            mark_credential_ref_invalid(old_pid, _err, source="reissue")
                        except Exception as _me:  # noqa: BLE001
                            log.warning(f"devbox: mark old credential invalid failed cid={old_cid}: {_me}")
                        try:
                            # 幂等的 mark_credential_ref_invalid 在「已是 invalid」时不写行；
                            # 这里无条件刷新原因，供页面/排障看到「回收成功但 mint 失败」的真因。
                            from src.kernel.session_manager import db as _db, db_lock as _lock
                            with _lock:
                                _c = _db.cursor()
                                _c.execute(
                                    "UPDATE grape_t_sandbox_provider_config SET validation_error=? "
                                    "WHERE id=? AND COALESCE(validation_status,'')='invalid'",
                                    (_err, str(old_pid or "")))
                                _db.commit()
                        except Exception as _we:  # noqa: BLE001
                            log.warning(f"devbox: write reissue failure reason failed cid={old_cid}: {_we}")
                        try:
                            from src.domains.mgmt.auth.audit import log_audit
                            log_audit("devbox_credential_reissue_failed",
                                      detail={"credential_id": str(old_cid), "provider_id": old_pid,
                                              "owner": owner,
                                              "reason": str(getattr(e, "detail", e))[:256]})
                        except Exception as _ae:  # noqa: BLE001
                            log.warning(f"devbox: reissue-failed audit failed cid={old_cid}: {_ae}")
                        log.warning(f"devbox: reissue failed after revoke, old credential kept "
                                    f"(invalid, reclaim stamp kept) cred={old_cid} owner={owner}: {e}")
                        raise
                    _purge_replaced_credential(old_cid)
                    try:
                        from src.domains.mgmt.auth.audit import log_audit
                        log_audit("devbox_credential_reissued",
                                  detail={"old_credential_id": str(old_cid),
                                          "new_credential_id": str(int(ex.get("credential_id") or 0)),
                                          "owner": owner, "scope": scope,
                                          "old_relay_key_id": key_id})
                    except Exception as _ae:  # noqa: BLE001 - 审计失败不阻断发凭据
                        log.warning(f"devbox: reissue-success audit failed cid={old_cid}: {_ae}")
                    guard.ok = True
                    return _cred_src.CredentialRef(
                        source=_cred_src.SOURCE_AK_SK_EXCHANGE,
                        credential_id=int(ex.get("credential_id") or 0),
                        provider_id=str(ex.get("provider_id") or ""),
                        provider_platform=DEVBOX_PLATFORM,
                        scope=str(ex.get("scope") or scope),
                        api_key_available=True,
                        exchange=ex)
            except BaseException:
                # [P1-2] 任何失败都不制造冷却：下一次 reissue 必须能继续（非 409）。
                guard.ok = False
                raise

    def revalidate_current_user(self, user: dict) -> dict:
        """用户自助路径：personal/repo 允许在「缺失或 invalid」时换发。

        - 无凭据 → 有 AK/SK + relay 则换发并落库；无 AK/SK → 400 aksk_missing；
        - 有凭据且 valid → 409 already_valid（不换发）；
        - 有凭据且校验进行中 → 409 validation_in_progress（不换发）；
        - 有凭据且 invalid → 先回收旧 Key 再 mint（reissue），失败按原因码返回；
        - global 不走本路径（provider_id 维度重校验永远只探测）。
        """
        _relay_base()
        owner = user.get("username") or ""
        cid, _relay_key_name = _existing_auto_credential_info(owner)
        if cid:
            pid, _row = _provider_row_for_credential(cid)
            if not pid:
                raise HTTPException(status_code=409, detail={
                    "code": 409, "message": "凭据没有关联的 Provider，请吊销后重新生成"})
            _val = _provider_validation_for_credential(cid)
            _st = str(_val.get("validation_status") or "")
            if _st == "valid":
                raise HTTPException(status_code=409, detail={
                    "code": 409, "reason": "already_valid",
                    "message": "凭据已校验通过，无需重复校验"})
            if _val.get("validation_job_active") or _st == "validating":
                raise HTTPException(status_code=409, detail={
                    "code": 409, "reason": "validation_in_progress",
                    "message": "校验任务进行中，请稍候"})
            _scope = str((_cred_src.credential_row(cid) or {}).get("scope") or "user")
            ref = resolve_devbox_credential_source(
                credential_id=int(cid), user=user, allow_exchange=(_st == "invalid"),
                exchange_spec={"scope": _scope, "name": "", "max_sandboxes": 10})
            if ref.source == SOURCE_MISSING:
                _status, _detail = _missing_payload(ref)
                raise HTTPException(status_code=_status, detail=_detail)
            info = _queue_credential_validation(
                str(ref.provider_id or pid), int(ref.credential_id or cid), created_by=owner)
            if not info.get("queued"):
                raise HTTPException(status_code=503, detail={
                    "code": 503, "message": "校验任务入队失败，请稍后重试"})
            return {"id": int(ref.credential_id or cid), "provider_id": str(ref.provider_id or pid),
                    "validation_status": info.get("status") or "pending",
                    "validation_job_id": info.get("job_id") or "",
                    "source": ref.source, "validation": info,
                    "reissued": ref.source == SOURCE_AK_SK_EXCHANGE}

        # 无自动换发凭据：首次换发（personal/repo 允许；global 不走这里）。
        ref = resolve_devbox_credential_source(
            user=user, allow_exchange=True,
            exchange_spec={"scope": "user", "name": "", "max_sandboxes": 10})
        if ref.source == SOURCE_MISSING:
            _status, _detail = _missing_payload(ref)
            raise HTTPException(status_code=_status, detail=_detail)
        info = _queue_credential_validation(
            str(ref.provider_id or ""), int(ref.credential_id or 0), created_by=owner)
        if not info.get("queued"):
            raise HTTPException(status_code=503, detail={
                "code": 503, "message": "校验任务入队失败，请稍后重试"})
        return {"id": int(ref.credential_id or 0), "provider_id": str(ref.provider_id or ""),
                "validation_status": info.get("status") or "pending",
                "validation_job_id": info.get("job_id") or "",
                "source": ref.source, "validation": info,
                "reissued": False}


    @contextmanager
    def guard(self, owner: str, scope: str):
        """同 owner+scope 同时只允许一个换发流程（冷却/小时上限）。"""
        with _reissue_guard(owner, scope) as state:
            yield state

class QuotaGuard:
    """每用户一枚自动换发凭据的上限闸 + 跨进程 mint 锁。"""

    def has_existing(self, owner: str) -> bool:
        return bool(_existing_auto_credential(owner))

    def existing_info(self, owner: str) -> tuple:
        return _existing_auto_credential_info(owner)

    def ensure_create_allowed(self, owner: str) -> tuple:
        """create 前置闸：valid → 409 already_valid；其它占用 → 409 credential_already_exists。"""
        if not self.has_existing(owner):
            return None, ""
        existing_cid, existing_key = self.existing_info(owner)
        if existing_cid and _validation_status_for_credential(existing_cid) == "valid":
            raise HTTPException(status_code=409, detail={
                "code": 409, "reason": "already_valid",
                "message": "已存在一枚已校验通过的 DevBox 沙箱凭据（每用户限一枚），"
                           "如需重新生成请先吊销现有凭据"})
        if not existing_cid:
            # 兼容既有上限判据（测试/自定义来源注入）：有自动凭据但取不到 cid 时
            # 仍拒绝，避免在配额已占用时盲目再签发。
            raise HTTPException(status_code=409, detail={
                "code": 409, "reason": "credential_already_exists",
                "message": "已存在一枚 DevBox 沙箱凭据（每用户限一枚），如需重新生成请先吊销现有凭据"})
        return existing_cid, existing_key

    def lock(self, owner: str):
        """跨进程 mint 互斥（owner 维度；每用户限一枚的策略落点）。"""
        return _mint_guard(owner)

    def recent(self, owner: str) -> tuple:
        """锁内复核：最近一次已落库的自动换发凭据（响应丢失重试复用）。"""
        return _recent_auto_credential(owner)


_credential_service = CredentialService()
_reissue_policy = ReissuePolicy()
_quota_guard = QuotaGuard()

def resolve_devbox_credential_source(*, provider_id=None, credential_id=0,
                                     repo_key: str = "", user=None,
                                     allow_exchange: bool = False,
                                     exchange_spec: dict | None = None):
    return _credential_service.resolve(
        provider_id=provider_id, credential_id=credential_id, repo_key=repo_key,
        user=user, allow_exchange=allow_exchange, exchange_spec=exchange_spec)


def _exchange_devbox_credential(user: dict, spec: dict,
                                ak: str = "", sk: str = "") -> dict:
    return _credential_service.mint(user, spec, ak=ak, sk=sk)


def _devbox_exchange(user: dict, spec: dict, ref) -> "_cred_src.CredentialRef":
    return _credential_service.exchange(user, spec, ref)


def _revalidate_provider(provider_id: str, credential_id: int, user: dict) -> dict:
    return _credential_service.revalidate_provider(provider_id, credential_id, user)


def revoke_relay_key_for_credential(credential_id, owner_name: str = "") -> dict | None:
    return _credential_service.revoke(credential_id, owner_name)


def _reissue_devbox_credential(user: dict, spec: dict,
                               ref) -> "_cred_src.CredentialRef":
    return _reissue_policy.reissue(user, spec, ref)


def _revalidate_current_user(user: dict) -> dict:
    return _reissue_policy.revalidate_current_user(user)


# 校验失败（invalid）时按平台注册 cleanup 处理器：provider_validation 只查注册表，
# 未知平台 no-op（Cube 等不受影响）；只注册回调，不产生 mgmt.public ↔ routes 边。
from src.domains.mgmt import provider_validation as _provider_validation

_provider_validation.register_cleanup_handler(
    DEVBOX_PLATFORM, _credential_service.invalid_cleanup)
