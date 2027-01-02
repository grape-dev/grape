import re
import shlex
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from src.api.deps import require_no_session_token
from src.domains.mgmt.user import db as user_db
from src.domains.runtime import public as _rt_devstage
from src.kernel.audit.decorators import audited

DevStageError = _rt_devstage.DevStageError
_resolve_base_url = _rt_devstage.devstage_base_url
_request = _rt_devstage.devstage_request
_list_envs = _rt_devstage.devstage_list_environments
_create_env = _rt_devstage.devstage_create_environment
_start_env = _rt_devstage.devstage_start_environment
_stop_env = _rt_devstage.devstage_stop_environment
_delete_env = _rt_devstage.devstage_delete_environment
_list_specs = _rt_devstage.devstage_list_specs
from src.kernel.config import log

router = APIRouter(prefix="/api/devstage", tags=["devstage"])


def _get_ak_sk(user: dict) -> tuple:
    cred = user_db.get_credential(user["id"], "huawei_cloud") or {}
    ak = (cred.get("ak") or "").strip()
    sk = (cred.get("sk") or "").strip()
    if not ak or not sk:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "请在 General Settings 配置 Huawei Cloud Access Key/Secret Key"
        })
    return ak, sk


def _annotate_worker_online(envs: list) -> None:
    if not envs:
        return
    from datetime import datetime, timezone

    from src.domains.runtime import public as runtime_public
    from src.domains.runtime.public import derive_runtime_health
    now_ts = datetime.now(timezone.utc).timestamp()
    cred_map: dict[str, str] = {}
    try:
        try:
            from src.kernel.gsb.provider import get_service as _gs
            _rows = _gs("runtime").get_credential_health_rows()
        except Exception as _ge:
            from src.kernel.config import log as _lg
            _lg.debug(f"devstage: provider credential rows failed, fallback: {_ge}")
            _rows = runtime_public.credential_health_rows_any()
        for cname, cstatus, last_seen in _rows:
            if not cname:
                continue
            h = derive_runtime_health(cstatus or "offline", last_seen, now_ts)
            cred_map[cname] = h
    except Exception as e:
        log.warning(f"_annotate_worker_online: DB query failed: {e}")
    for e in envs:
        env_name = e.get("name") or ""
        health = cred_map.get(env_name, "offline")
        e["worker_online"] = (health == "online")


class CreateEnvBody(BaseModel):
    name: str
    grape_server: str = ""
    grape_token: str = ""


_ENV_NAME_RE = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")
_GRAPE_TOKEN_RE = re.compile(r"^[a-zA-Z0-9._~-]{1,256}$")
_GRAPE_SERVER_RE = re.compile(
    r"^https?://(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])(?::\d{1,5})?$")


def _validate_env_name(name: str) -> str:
    if not _ENV_NAME_RE.fullmatch(name or ""):
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "name 仅允许 1-64 位字母、数字、点、下划线、连字符",
        })
    return name


def _validate_grape_token(token: str) -> str:
    if token and not _GRAPE_TOKEN_RE.fullmatch(token):
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "grape_token 含有不安全字符",
        })
    return token


def _validate_grape_server(value: str) -> str:
    raw = (value or "").strip().rstrip("/")
    if not raw:
        return ""
    if not _GRAPE_SERVER_RE.fullmatch(raw):
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "grape_server 必须是合法的 http/https origin",
        })
    try:
        parts = urlsplit(raw)
        _ = parts.port  # 触发端口校验：非法端口会在此抛 ValueError
    except ValueError:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "grape_server 端口不合法",
        })
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "grape_server 必须是合法的 http/https origin",
        })
    return raw


@router.get("/config", operation_id="devstage_config_get", summary="Get DevStage config", description="Gets the DevStage config state.")
def get_devstage_config(user: dict = Depends(require_no_session_token)):
    base_url = _resolve_base_url()
    cred = user_db.get_credential(user["id"], "huawei_cloud") or {}
    return {
        "base_url": base_url,
        "configured": bool(base_url),
        "ak_exists": bool(cred.get("ak")),
        "sk_exists": bool(cred.get("sk")),
    }


@router.put("/config", operation_id="devstage_config_update", summary="Update DevStage config", description="Updates the DevStage config.")
@audited
def update_devstage_config(body: dict | None = None, user: dict = Depends(require_no_session_token)):
    body = body or {}
    url = (body.get("base_url") or "").strip().rstrip("/")
    if url:
        if not url.startswith("http"):
            raise HTTPException(status_code=400, detail={"code": 400, "message": "API 地址必须以 http:// 或 https:// 开头"})
        user_db.set_meta_value("devstage_base_url", url)
    ak = (body.get("ak") or "").strip()
    sk = (body.get("sk") or "").strip()
    if ak or sk:
        cred = user_db.get_credential(user["id"], "huawei_cloud") or {}
        if ak:
            cred["ak"] = ak
        if sk:
            cred["sk"] = sk
        user_db.set_credential(user["id"], "huawei_cloud", cred)
    return {"message": "DevStage 配置已更新"}


@router.get("/templates", operation_id="devstage_templates", summary="List available templates", description="Lists available templates.")
def list_templates(user: dict = Depends(require_no_session_token)):
    ak, sk = _get_ak_sk(user)
    try:
        r = _request("GET", "/open-api-public/v1/templates", ak, sk)
        content = (r if isinstance(r, dict) else {}).get("content", [])
        templates = []
        for t in content:
            cfg = t.get("config") or {}
            img = t.get("image_info") or {}
            templates.append({
                "uuid": t.get("uuid", ""),
                "name": t.get("name", ""),
                "image_name": img.get("name", ""),
                "container_type": t.get("container_type", ""),
                "is_public": t.get("is_public", False),
                "description": t.get("description", ""),
                "conditions": cfg.get("conditions", {}),
            })
        return {"templates": templates}
    except DevStageError as e:
        raise HTTPException(status_code=502, detail={"code": e.code, "message": str(e)})


@router.get("/specs", operation_id="devstage_specs", summary="List available specs", description="Lists available specs.")
def list_specs(template_id: str = "", user: dict = Depends(require_no_session_token)):
    ak, sk = _get_ak_sk(user)
    try:
        specs = _list_specs(ak, sk, template_id)
        return {"specs": specs}
    except DevStageError as e:
        raise HTTPException(status_code=502, detail={"code": e.code, "message": str(e)})


def GRAPE_AI_DEVSPACE_TEMPLATE() -> str:
    from src.kernel.config import get_devstage_template_id
    return get_devstage_template_id()


def _create_env_call_args(body: dict) -> dict:
    from src.kernel.config import get_devstage_flavor
    f = get_devstage_flavor()
    return {
        "template_id": GRAPE_AI_DEVSPACE_TEMPLATE(),
        "flavor_id": f["flavor_id"],
        "cores": f["cores"],
        "memory": f["memory"],
        "arch": f["arch"],
    }


@router.get("/environments", operation_id="devstage_environments", summary="List dev environments", description="Lists DevStage environments created from the Grape AI Devspace template, with worker_online flags.")
def list_environments(user: dict = Depends(require_no_session_token)):
    ak, sk = _get_ak_sk(user)
    try:
        envs = _list_envs(ak, sk)
        filtered = []
        for e in envs:
            tpl = (e.get("template_id") or "").strip()
            env_vars = e.get("_env_vars") or {}
            if tpl == GRAPE_AI_DEVSPACE_TEMPLATE() and env_vars.get("GRAPE_DEV_SERVER"):
                filtered.append(e)
        if not filtered and envs:
            tpl_only = [e for e in envs if (e.get("template_id") or "").strip() == GRAPE_AI_DEVSPACE_TEMPLATE()]
            if tpl_only:
                log.warning(f"GRAPE_DEV_SERVER 过滤后为空，回退到仅按 template_id 过滤，匹配 {len(tpl_only)} 个")
                filtered = tpl_only
            else:
                log.warning(f"过滤后为空但原始列表有 {len(envs)} 个环境，回退返回全部")
                filtered = envs

        for e in filtered:
            e.pop("_env_vars", None)

        _annotate_worker_online(filtered)

        return {"environments": filtered}
    except DevStageError as e:
        raise HTTPException(status_code=502, detail={"code": e.code, "message": str(e)})


@router.post("/environments", operation_id="devstage_environment_create", summary="Create dev environment", description="Creates a dev environment (default AI DEVSPACE template; auto specs, auto power-on, auto credential injection).")
@audited
def create_environment(body: CreateEnvBody, user: dict = Depends(require_no_session_token)):
    _validate_env_name(body.name)
    grape_token = _validate_grape_token(body.grape_token)
    grape_server = _validate_grape_server(body.grape_server)
    ak, sk = _get_ak_sk(user)
    _args = _create_env_call_args(body.model_dump())
    template_id = _args["template_id"]
    flavor_id = _args["flavor_id"]
    cores = _args["cores"]
    memory = _args["memory"]
    arch = _args["arch"]
    try:
        env_vars = None
        init_scripts = None
        if grape_server and grape_token:
            _server_base = ""
            try:
                from src.domains.mgmt.user.db import get_worker_connect_url
                _server_base = (get_worker_connect_url() or "").strip().rstrip("/")
            except Exception:
                pass
            _grape_server = grape_server
            if _server_base and _grape_server != _server_base:
                log.info(
                    f"devstage: grape_server overridden by worker_connect_url "
                    f"(frontend={_grape_server} -> {_server_base})")
                _grape_server = _server_base
            env_vars = {
                "GRAPE_DEV_SERVER": _grape_server,
                "GRAPE_DEV_TOKEN": grape_token,
                "AK": ak,
                "SK": sk,
            }
            init_scripts = [
                {"command": f"curl -fsSL {shlex.quote(_grape_server + '/api/runtime/install')} -o /tmp/install.sh"},
                {"command": (
                    f"bash /tmp/install.sh --token {shlex.quote(grape_token)}"
                    f" --server {shlex.quote(_grape_server)}"
                    f" --device {shlex.quote(body.name)}"
                    f" --root"
                )},
            ]
        devstage_id = _create_env(
            ak, sk, name=body.name, cores=cores,
            arch=arch, memory=memory,
            flavor_id=flavor_id, template_id=template_id,
            env_vars=env_vars, init_scripts=init_scripts,
        )
        return {"devstage_id": devstage_id, "message": "创建成功"}
    except DevStageError as e:
        raise HTTPException(status_code=502, detail={"code": e.code, "message": str(e)})


@router.post("/environments/{action}", operation_id="devstage_environment_action", summary="Dev environment start/stop", description="Starts/stops an environment.")
@audited
def environment_action(action: str, body: dict | None = None, user: dict = Depends(require_no_session_token)):
    body = body or {}
    if action not in ("start", "stop"):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "action must be start/stop"})
    devstage_id = (body.get("devstage_id") or "").strip()
    if not devstage_id:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "devstage_id required"})
    ak, sk = _get_ak_sk(user)
    try:
        if action == "start":
            return _start_env(ak, sk, devstage_id)
        else:
            return _stop_env(ak, sk, devstage_id)
    except DevStageError as e:
        raise HTTPException(status_code=502, detail={"code": e.code, "message": str(e)})


@router.delete("/environments/{devstage_id}", operation_id="devstage_environment_delete", summary="Delete dev environment", description="Deletes a dev environment and its worker credential.")
@audited
def delete_environment(devstage_id: str, user: dict = Depends(require_no_session_token)):
    ak, sk = _get_ak_sk(user)
    env_name = ""
    found = False
    list_ok = False
    try:
        envs = _list_envs(ak, sk)
        list_ok = True
        for e in envs:
            if e.get("id") == devstage_id:
                found = True
                env_name = e.get("name", "")
                break
    except DevStageError:
        log.warning(f"devstage delete: pre-check list failed for {devstage_id}, fall through to delete")
    if list_ok and not found:
        raise HTTPException(status_code=404, detail={
            "code": 404,
            "message": "DevStage environment not found",
        })
    try:
        result = _delete_env(ak, sk, devstage_id)
    except DevStageError as e:
        if e.not_found:
            log.info(f"devstage delete: upstream not-found for {devstage_id}: {e}")
            raise HTTPException(status_code=404, detail={
                "code": 404,
                "message": "DevStage environment not found",
            })
        raise HTTPException(status_code=502, detail={"code": e.code, "message": str(e)})
    if env_name:
        try:
            from src.domains.runtime import public as runtime_public
            _owner_name = str(user.get("username") or "").strip()
            _purged = runtime_public.purge_env_credential_any(env_name, _owner_name)
            rids = [int(x) for x in (_purged.get("rids") or [])]
            if rids:
                from src.kernel.session_manager import db as sm_db
                from src.kernel.session_manager import db_lock as sm_lock
                with sm_lock:
                    c = sm_db.cursor()
                    for _start in range(0, len(rids), 400):
                        _chunk = rids[_start:_start + 400]
                        _ph = ",".join("?" * len(_chunk))
                        c.execute(
                            f"DELETE FROM devops_agent_runtime_binding WHERE runtime_id IN ({_ph})",
                            _chunk)
                    sm_db.commit()
            if _purged.get("found"):
                log.info(f"删除环境 {env_name} 的凭据 (id={_purged.get('cid')}) 及关联 runtime: "
                         f"engines={_purged.get('engines')} caps={_purged.get('caps')} "
                         f"sessions={_purged.get('sessions')}")
        except Exception as ex:
            log.warning(f"删除环境 {env_name} 的 Worker 清理失败: {ex}")
    return result
