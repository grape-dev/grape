"""[DevBox 第四卡 12-02] AK/SK 自动换发沙箱凭据（设计：docs/devbox-docs/
2026-12-01-添加设备接华为DevBox沙箱-AKSK换发APIKey设计.md §4.2/4.6）。

链路：读 AK/SK（同 devstage 读法）→ 先查上限（每用户 1 枚，零 relay 调用）→
SDK-HMAC-SHA256 签发 relay API Key（复用 devstage_client._build_auth_header，
只换 base URL）→ 探活管理面 → 复用 settings.create_runtime_credential 落凭据
（extra_config 存 relay_key_id/name 供吊销回收）。签发后必落地或必回收：
任何后续失败调删除接口回滚，不留配额泄漏。

relay 端点来自 admin config（meta devbox_relay_url）——admin 未配置=功能关闭
（404），前端第四卡不渲染。SSRF 边界：端点是 admin 配的实例级属性，用户不可填。
"""
from src.kernel.audit.decorators import audited
import json
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from src.api.deps import require_org_member_or_admin
from src.kernel.config import log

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
    # JSON 时，后续 error_code 分支会读它——旧实现只在 with 分支赋值，实测抛
    # UnboundLocalError，把本应的 400/502 映射退化成 500。
    _status = None

    def _elapsed_ms() -> int:
        return int((time.monotonic() - _t0) * 1000)

    try:
        # [五源 rationale] relay 外呼超时 30s：对端为同区云内 relay 网关（华为云
        # devstation），正常 RTT 亚秒级；30s = 建连+TLS 握手+网关排队的最坏和，
        # 超过即判 relay 不可用走 fail 路径，不做更长等待（用户当面等第四卡响应）。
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
            raise HTTPException(status_code=502, detail={
                "code": 502, "message": f"DevBox 平台返回异常（HTTP {e.code}），请稍后重试；持续失败请联系管理员"})
        log.warning(f"devbox relay {method} {path} -> HTTP {_status} "
                    f"json body ({_elapsed_ms()}ms)")
    except (urllib.error.URLError, TimeoutError) as e:
        log.warning(f"devbox relay {method} {path} failed "
                    f"({type(e).__name__}: {e}) ({_elapsed_ms()}ms)")
        raise HTTPException(status_code=502, detail={
            "code": 502, "message": "无法连接 DevBox 平台，请稍后重试；持续失败请联系管理员检查网络/白名单"})
    # relay 包络：error_code 0000 = 成功（与沙箱管理 API 的 error/message 包络不同）
    if raw.get("error_code", "0000") != "0000":
        code, msg = raw.get("error_code", "?"), raw.get("error_msg", "")
        log.warning(f"devbox relay {method} {path} -> error_code={code} "
                    f"({_elapsed_ms()}ms)")
        if code in ("98310005", "HD.97420226"):
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": "AK/SK 验证失败，请检查 General Settings 中的配置"})
        # [配额适配 12-03] 实测（账号 20 枚 Key 打满）：平台对超额不回
        # HTTP 4xx，而是 200 包络 error_code=13002 "API key limit exceeded
        # for this scope"。落通用 502「请稍后重试」会误导——配额满重试无意义，
        # 唯一出路是去 DevBox 控制台清理 Key。特判成可行动的 400 文案
        # （上限数字不写死，平台配额可调）。
        if code == "13002":
            # console_url 供前端把「DevBox API Key 控制台」渲染成超链接
            # （链接本身暂写死，admin 可配置化见 docs todo 2026-12-03）。
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": "DevBox API Key 数量已达平台上限，无法自动换发；"
                           "请前往 DevBox API Key 控制台"
                           "删除不再使用的 API Key 后重试",
                "console_url": "https://devstation.connect.huaweicloud.com/space/devbox/apikey"})
        raise HTTPException(status_code=502, detail={
            "code": 502, "message": f"DevBox 平台返回错误 {code}：{msg}；请稍后重试，持续失败请联系管理员"})
    return raw.get("result") or {}


def _relay_delete_key(ak: str, sk: str, key_id: str) -> bool:
    """删除 relay Key（回收/回滚用）。失败返回 False，不抛——调用方决定语义。

    [动词修复 12-02] 原用 POST → APIGW.0101（API 不存在），实测真动词是
    DELETE /open-api-public/v1/relay/api-keys/{id}（列表端点 GET 同路径核实）。
    """
    try:
        _relay_request("DELETE", f"/open-api-public/v1/relay/api-keys/{key_id}", ak, sk)
        return True
    except Exception as e:
        log.warning(f"devbox: relay key delete failed (id={key_id}): {e}")
        return False


def _existing_auto_credential_info(owner_name: str):
    """[12-03 已生成态] owner 名下 active 自动换发凭据 (cid, relay_key_name)。

    与 _existing_auto_credential 同一判据（relay_key_id 档案），多带 API Key 名——
    Key 名是对回 DevBox 平台侧那枚 Key 的线索（吊销回收链有留钥场景，
    留钥时按名去 devstation 手工清理）。无 → (None, '')。
    """
    from src.domains.runtime.public import active_sandbox_credential_ids
    ids = active_sandbox_credential_ids(owner_name, "devbox")
    if not ids:
        return None, ""
    from src.kernel.bulk_read import reader
    with reader() as c:
        ph = ",".join("?" * len(ids))
        c.execute(
            "SELECT runtime_credential_id, extra_config FROM grape_t_sandbox_provider_config "
            f"WHERE runtime_credential_id IN ({ph})", tuple(ids))
        for cid, raw in (c.fetchall() or []):
            try:
                extra = json.loads(raw) if raw else {}
            except Exception as _e:  # noqa: BLE001 - 损坏档案降级为无 relay 凭据，留线索
                log.debug(f"devbox provider extra_config unparsable (credential={cid}): {_e}")
                extra = {}
            if isinstance(extra, dict) and (extra.get("relay_key_id") or "").strip():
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
def devbox_credential_status(user: dict = Depends(require_org_member_or_admin)):
    _relay_base()  # 404 门控与 POST 同口径（admin 未配置 relay 时第四卡不可见，此端点防御性兜底）
    owner = user.get("username") or ""
    # [二期 12-05] 第四卡一键安装门：池里有健康安装机才渲染一键安装主按钮，
    # 否则维持命令复制形态。查询失败按不可用降级（门是建议性的，永不抛）。
    from src.domains.mgmt.routes import install as _install_routes
    try:
        pool_ok = _install_routes.install_pool_available()
    except Exception as _pe:  # noqa: BLE001 - 门控建议性
        log.warning(f"devbox: install pool check failed: {_pe}")
        pool_ok = False
    cid, relay_key_name = _existing_auto_credential_info(owner)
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
    return {"exists": True, "credential": {
        "id": int(cid), "name": name, "scope": scope,
        "relay_key_name": relay_key_name or ""},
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
def devbox_credentials_install_status(user: dict = Depends(require_org_member_or_admin)):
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
    # 2026-12-07：页面只显示 failure_reason 时，真因（脚本 tail）等于被藏起来。
    # 尾 8 行随记录下发；仅终态失败给，成功不给（省载荷）。
    _log = ""
    if _failed and excerpt:
        _lines = [ln for ln in str(excerpt).splitlines() if ln.strip()]
        _log = "\n".join(_lines[-8:])[:1200]
    return {"record": {"id": str(rid or ""), "status": str(status or ""),
                       "device_name": str(device or ""), "host_name": str(host or ""),
                       "credential_name": str(cred_name or ""),
                       "failure_reason": (str(reason or "") if _failed else ""),
                       "log_excerpt": _log}}


@router.post("/api/devbox/credentials", operation_id="devbox_credentials_auto_create",
             summary="Create DevBox sandbox credential via AK/SK auto-provision",
             description="Auto-provisions a DevBox sandbox credential: signs the "
             "user's Huawei Cloud AK/SK (from General Settings) against the admin-"
             "configured relay endpoint to mint a DevBox API key, probes the "
             "sandbox API, then reuses the standard sandbox credential chain. "
             "Limit: one auto-provisioned devbox credential per user; revoke "
             "first to regenerate. Relay keys are rolled back (deleted) if any "
             "step after minting fails.")
@audited
def create_devbox_credential(body: DevBoxAutoCredBody,
                             user: dict = Depends(require_org_member_or_admin)):
    _relay_base()  # 404 门控（admin 未配置）
    ak, sk = _get_ak_sk(user)
    owner = user.get("username") or ""

    # 先查后签：上限拒绝零外部调用、零配额消耗（§4.6.2）
    if _existing_auto_credential(owner):
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "message": "已存在一枚 DevBox 沙箱凭据（每用户限一枚），如需重新生成请先吊销现有凭据"})

    # 签发（Key 只在本次响应出现一次，当场捕获；id/name 存档供吊销回收）。
    # [12-03 裁定] 命名不带用户名（平台侧 Key 列表不暴露 grape 账号名）：
    # grape-devbox-<时间戳>。
    key_name = f"grape-devbox-{time.strftime('%Y%m%d%H%M%S')}"
    result = _relay_request(
        "POST", "/open-api-public/v1/relay/api-key", ak, sk,
        body={"name": key_name, "scope": "devbox"})
    api_key = (result.get("api_key") or "").strip()
    key_id = (result.get("id") or "").strip()
    if not api_key or not key_id:
        raise HTTPException(status_code=502, detail={
            "code": 502, "message": "平台响应异常（缺少 API Key），请稍后重试；持续失败请联系管理员"})

    def _rollback(reason_msg: str, status_code: int):
        """签发后必落地或必回收——回滚 relay Key 再失败（防配额泄漏）。"""
        if not _relay_delete_key(ak, sk, key_id):
            log.warning(f"devbox: orphaned_relay_key name={key_name} id={key_id}")
        raise HTTPException(status_code=status_code, detail={
            "code": status_code, "message": reason_msg})

    # 探活：Key 有效但管理面不通不落凭据（防「凭据建了 Provider 死」）
    from src.domains.runtime.agents.sandbox.backends.devbox import DevBoxAdapter
    probe_cfg = {"api_url": _devbox_api_url(), "api_key": api_key}
    templates = []
    try:
        templates = DevBoxAdapter().list_templates(probe_cfg) or []
    except Exception as e:
        if "401" in str(e) or "403" in str(e):
            _rollback("AK/SK 有效，但该账号似乎未开通 DevBox 服务，请先在 devstation 开通后重试", 400)
        _rollback("API Key 已签发，但沙箱平台连接异常，本次未创建——请稍后重试；持续失败请联系管理员", 502)
    templates = templates or []

    # 落凭据：复用现有沙箱凭据生成链（extra 存回收档案）
    from .settings import create_runtime_credential, RuntimeCredBody
    extra = {"relay_key_id": key_id, "relay_key_name": key_name}
    # 沙箱实例并发数上限（第四卡表单输入）：与 sandbox-providers 面同口径钳制
    # 1~20（settings.py 同款 clamp——越界值回落 10，不 fail-fast 让用户整卡重来）。
    try:
        _ms = int(body.max_sandboxes)
    except (TypeError, ValueError):
        _ms = 10
    if _ms < 1 or _ms > 20:
        _ms = 10
    try:
        cred = create_runtime_credential(
            RuntimeCredBody(
                name=(body.name or "").strip() or key_name,
                scope=body.scope, repo_key=body.repo_key,
                cred_type="sandbox", platform="devbox",
                platform_endpoint=_devbox_api_url(),
                platform_api_key=api_key,
                max_sandboxes=_ms,
                platform_extra_config=extra),
            user=user)
    except HTTPException:
        # [CS3-04] 回滚已签发的 relay Key 后原样抛出：create_runtime_credential 的
        # 400/409（参数非法/每用户限一枚）是给用户的最终语义，改写为 500「请重试」
        # 会让用户重试无效动作并丢失冲突原因。回滚失败只留痕，不覆盖原异常。
        if not _relay_delete_key(ak, sk, key_id):
            log.warning(f"devbox: orphaned_relay_key name={key_name} id={key_id}")
        raise

    # [机器池 2026-12] 凭据生成后触发自动安装：有健康安装机 → 排一条 pending
    # 安装任务（选机+占位原子）；无/满 → 不排队（凭据保留，用户手动装命令照旧
    # 可用——spec §9 失败/不可用不牵动凭据生命周期）。排队失败绝不影响凭据本体。
    install_info = {"queued": False, "record_id": "", "host_name": ""}
    try:
        from src.domains.mgmt.routes import install as _install_routes
        if _install_routes.install_pool_available():
            install_info.update(_install_routes._queue_install_record(
                owner_name=owner, credential_id=int(cred.get("id") or 0),
                token=cred.get("token") or ""))
            install_info["queued"] = True
        else:
            install_info["reason"] = "no healthy install host available"
    except HTTPException as _iq:
        install_info["reason"] = str(_iq.detail or "")
    except Exception as _iq_e:  # noqa: BLE001 - 排队失败不影响凭据交付
        log.warning(f"devbox: auto install queue failed: {_iq_e}")
        install_info["reason"] = "auto install queue failed (credential kept)"

    return {
        "id": cred.get("id"), "token": cred.get("token"),
        "name": cred.get("name"), "scope": cred.get("scope"),
        "relay_key_name": key_name,
        "templates_detected": len(templates),
        "install": install_info,
    }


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

def revoke_relay_key_for_credential(credential_id, owner_name: str = "") -> dict | None:
    """吊销链回收钩子：凭据的 Provider extra_config 带 relay_key_id 才回收
    （仅本卡自动换发的 Key；手动手填的外部 Key 不碰）。返回清理结果对象
    （None=无档案不需要回收）。relay 删除失败不阻断本地吊销——调用方把
    本结果附进吊销响应，UI 弹窗指引用户手动清理。

    [次序修复 12-02] 吊销主流程 purge 凭据行先于本钩子：owner 必须由调用方
    在 purge 之前捕获显式传入（兜底仍反查，行存在时可命中）。
    """
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT extra_config FROM grape_t_sandbox_provider_config "
            "WHERE runtime_credential_id=?", (credential_id,))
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
    if not ok:
        log.warning(f"devbox: orphaned_relay_key name={name} id={key_id}")
    return {
        "status": "ok" if ok else "failed",
        "key_name": name,
        "cleanup_url": _relay_base() + _KEYS_PAGE_PATH,
    }
