from src.kernel.audit.decorators import audited
import json
import os
import re
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security.api_key import APIKeyHeader
from pydantic import BaseModel

from src.kernel.config import log
from src.kernel.id_gen import uuid7_str
from src.kernel.session_manager import db, db_lock

router = APIRouter(prefix="/api/plugins", tags=["plugins"])

_EVIDENCE_RE = re.compile(r"(#\d+|https?://\S+)")
_URI_RE = re.compile(r"viking://[^\s\"'<>\\]+", re.IGNORECASE)
_RESOURCES_RE = re.compile(r"^\s*viking://resources/([^/]+)/", re.IGNORECASE)

_SNAPSHOT_PLUGINS_ENV = "PLUGIN_SNAPSHOT_PLUGINS"
_WHITELIST_ENV = "PLUGIN_ALLOWED_BASE_URLS"
_DEFAULT_SNAPSHOT_PLUGINS = "hd-openviking"


def _ensure_table() -> None:
    with db_lock:
        db.cursor().execute(
            """
            CREATE TABLE IF NOT EXISTS grape_t_plugin_verified_uris (
                uri TEXT PRIMARY KEY,
                plugin TEXT NOT NULL,
                evidence TEXT NOT NULL,
                repo_key TEXT DEFAULT '',
                verified_at TEXT DEFAULT (datetime('now'))
            )
            """
        )
        db.commit()


_ensure_table()


class ExecBody(BaseModel):
    command: str
    args: dict = {}
    evidence: str = ""


def _load_manifest_any(name: str) -> dict | None:
    with db_lock:
        row = db.cursor().execute(
            "SELECT manifest FROM grape_t_plugin WHERE name=? AND status='active'", (name,)
        ).fetchone()
    if not row or not row[0]:
        return None
    try:
        return json.loads(row[0])
    except Exception:
        return None


def _repo_names() -> set[str]:
    with db_lock:
        rows = db.cursor().execute("SELECT repo_key FROM managed_repos").fetchall()
    names = set()
    for (rk,) in rows or []:
        seg = str(rk or "").rsplit("/", 1)
        if len(seg) == 2 and seg[1]:
            names.add(seg[1].lower())
    return names


def _verified_uris(plugin: str) -> set[str]:
    with db_lock:
        rows = db.cursor().execute(
            "SELECT uri FROM grape_t_plugin_verified_uris WHERE plugin=?", (plugin,)
        ).fetchall()
    return {r[0] for r in rows or []}


def _record_verified(uris, plugin: str, evidence: str, repo_key: str) -> None:
    with db_lock:
        c = db.cursor()
        for u in uris:
            c.execute(
                "INSERT OR REPLACE INTO grape_t_plugin_verified_uris (uri, plugin, evidence, repo_key) "
                "VALUES (?,?,?,?)",
                (u, plugin, evidence, repo_key),
            )
        db.commit()


def _collect_uris(obj, out: list) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("uri", "to", "path", "url") and isinstance(v, str):
                out.extend(_URI_RE.findall(v))
            _collect_uris(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _collect_uris(v, out)
    elif isinstance(obj, str):
        out.extend(_URI_RE.findall(obj))


def _filter_and_label(result_text: str, plugin: str, own_repo_name: str):
    filtered, claims, verified_hits = [], [], []
    known_repos = _repo_names()
    verified = _verified_uris(plugin)
    try:
        parsed = json.loads(result_text)
    except Exception:
        parsed = None
    if parsed is None:
        return None, filtered, claims

    def walk(node):
        if isinstance(node, dict):
            uri = node.get("uri")
            if isinstance(uri, str):
                m = _RESOURCES_RE.match(uri)
                seg = m.group(1).lower() if m else None
                if seg and seg != own_repo_name and seg in known_repos:
                    filtered.append(uri)
                    node["_filtered"] = True
                elif uri in verified:
                    node["claim"] = False
                    verified_hits.append(uri)
                else:
                    node["claim"] = True
                    claims.append(uri)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(parsed)
    def prune(node):
        if isinstance(node, list):
            kept = []
            for v in node:
                if isinstance(v, dict) and v.get("_filtered"):
                    continue
                prune_in_place(v)
                kept.append(v)
            node[:] = kept
        elif isinstance(node, dict):
            for v in node.values():
                prune_in_place(v)

    def prune_in_place(v):
        if isinstance(v, (dict, list)):
            prune(v)

    prune(parsed)
    return parsed, filtered, claims


def _snapshot_commit(base_url: str, headers: dict, timeout: float,
                     write_uri: str = "") -> None:
    import requests

    snap_paths = [write_uri] if write_uri else ["viking://resources/"]
    try:
        resp = requests.post(
            base_url.rstrip("/") + "/api/v1/snapshot/commit",
            json={"message": "grape plugin-exec pre-write snapshot",
                  "paths": snap_paths},
            headers=headers, timeout=timeout,
        )
    except Exception as e:
        raise HTTPException(502, detail={
            "code": 502, "error_code": "PLUGIN_SNAPSHOT_FAILED", "message": f"快照请求失败: {e}"})
    if resp.status_code >= 400:
        raise HTTPException(502, detail={
            "code": 502, "error_code": "PLUGIN_SNAPSHOT_FAILED",
            "message": f"快照提交失败 HTTP {resp.status_code}（写已拒绝）"})


def _audit(plugin: str, command: str, outcome: str, duration_ms: int,
           exit_code, session_key: str, repo_key: str, error: str = "") -> None:
    with db_lock:
        db.cursor().execute(
            "INSERT INTO grape_t_plugin_call_logs (id, dedup_key, ts, plugin, command, adapter, duration_ms, "
            "exit_code, outcome, runtime_id, task_id, repo_key, error_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (uuid7_str(), uuid.uuid4().hex, time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
             plugin, command, "rest", duration_ms, exit_code, outcome, "",
             session_key, repo_key, error or ""),
        )
        db.commit()


_authorization = APIKeyHeader(name="Authorization", auto_error=False)


def _session_token_user(authorization: str = Depends(_authorization)) -> dict:
    from src.kernel.auth_sdk.auth_token import verify_session_token
    token = (authorization or "").removeprefix("Bearer ").strip()
    info = verify_session_token(token) if token else None
    if not info:
        raise HTTPException(401, detail={"code": 401, "message": "需要有效的 tk_ 会话 token"})
    return info


@router.post("/{name}/exec", operation_id="plugins_exec",
             summary="Execute plugin command (server-side Runner, tk_ only)",
             description="安全执行面：tk_ 鉴权 → base_url 白名单 → 服务端取凭据 → "
                         "命令白名单/分级 → 读：成员过滤+声明标记；写：证据门禁+落账前快照。"
                         "引擎全程不接触插件凭据。")
@audited
def exec_plugin_command(name: str, body: ExecBody,
                        tk: dict = Depends(_session_token_user)):
    from src.domains.mgmt.plugin_runner.runner import PluginRunner, PluginRunnerError
    from src.domains.mgmt.plugin_runner.errors import TransportError, CallTimeout

    manifest = _load_manifest_any(name)
    if not manifest:
        raise HTTPException(404, detail={"code": 404, "message": f"插件不存在: {name}"})

    cmd = next((c for c in (manifest.get("commands") or [])
                if c.get("name") == body.command), None)
    if not cmd:
        raise HTTPException(404, detail={
            "code": 404, "message": f"命令未在插件 manifest 声明: {body.command}"})
    level = str(cmd.get("level") or "read").lower()

    rest = ((cmd.get("adapters") or {}).get("rest"))
    adapter_def = next((a for a in (manifest.get("adapters") or [])), None)
    if not rest or not adapter_def:
        raise HTTPException(400, detail={
            "code": 400, "message": "插件缺 http adapter/rest 定义，exec 暂仅支持 http 型"})
    _cell_base_url = ""
    base_url = str(adapter_def.get("base_url") or "").rstrip("/")

    from src.domains.mgmt.user.db import get_credential
    cred_spec = (manifest.get("credentials") or [None])[0] or {}
    cred_key = cred_spec.get("key") or cred_spec.get("name") or ""
    secret = ""
    cell_revoked = False
    from src.domains.mgmt.auth import credential_cell
    if credential_cell.is_cell_managed_credential(cred_key, cred_spec):
        _uid = tk.get("user_id") or ""
        _task_org = 0
        try:
            _mr = db.cursor().execute(
                "SELECT org_id FROM managed_repos WHERE repo_key=? LIMIT 1",
                (str(tk.get("repo_key") or ""),)).fetchone()
            if _mr and _mr[0]:
                _task_org = int(_mr[0] or 0)
        except Exception:
            _task_org = 0
        try:
            cell = credential_cell.resolve_cell(_uid, org_id=(_task_org or None))
            if cell:
                secret = str(cell.get("secret") or "")
                _cell_base_url = str(cell.get("base_url") or "").rstrip("/")
            elif credential_cell.has_revoked_cell(_uid):
                cell_revoked = True
        except Exception as _ce:
            log.warning(f"exec: credential cell resolve failed for user={tk.get('user_id')}: {_ce}")
    if not secret and not cell_revoked:
        cred_cfg = get_credential(tk.get("user_id") or 0, f"plugin:{name}") or {}
        secret = str(cred_cfg.get(cred_key) or "")
    if not secret:
        _reason = ("用户 OV 凭据格子已被管理员吊销（存量自配不复活，"
                   f"请管理员重新配置格子）: {cred_key}（plugin:{name}）"
                   if cell_revoked else
                   f"用户未配置插件凭据 {cred_key}（plugin:{name}）")
        raise HTTPException(400, detail={
            "code": 400, "error_code": "PLUGIN_CREDENTIAL_MISSING",
            "message": _reason})

    if _cell_base_url:
        base_url = _cell_base_url

    whitelist = [u.strip().rstrip("/") for u in
                 os.environ.get(_WHITELIST_ENV, "").split(",") if u.strip()]
    if not whitelist:
        raise HTTPException(503, detail={
            "code": 503, "error_code": "PLUGIN_WHITELIST_UNSET",
            "message": f"服务端未配置 {_WHITELIST_ENV}，exec 全局拒绝（deny by default）"})
    if base_url not in whitelist:
        _src = "凭据格子" if _cell_base_url and base_url == _cell_base_url else "插件 manifest"
        raise HTTPException(403, detail={
            "code": 403, "error_code": "PLUGIN_BASE_URL_BLOCKED",
            "message": f"{_src} base_url 不在实例白名单内: {base_url}"})

    snapshot_committed = False
    snapshot_plugins = [p.strip() for p in
                        os.environ.get(_SNAPSHOT_PLUGINS_ENV,
                                       _DEFAULT_SNAPSHOT_PLUGINS).split(",") if p.strip()]
    if level == "write":
        if not _EVIDENCE_RE.search(body.evidence or ""):
            raise HTTPException(400, detail={
                "code": 400, "error_code": "PLUGIN_WRITE_EVIDENCE_REQUIRED",
                "message": "写命令必须带 evidence（issue/PR 引用），无证据不落账"})
        if name in snapshot_plugins:
            snap_headers = {}
            inject = str(cred_spec.get("inject") or "")
            if inject.startswith("header:"):
                snap_headers[inject.split(":", 1)[1]] = secret
            write_uri = str((body.args or {}).get("uri")
                           or (body.args or {}).get("to") or "")
            _snapshot_commit(base_url, snap_headers, 10.0, write_uri)
            snapshot_committed = True

    auth = dict(adapter_def.get("auth") or {})
    auth.setdefault("credential", cred_key)
    inject = str(auth.get("inject") or "")
    if inject.startswith("header:") and "header" in inject:
        auth["header"] = inject.split(":", 1)[1].strip()
        auth["inject"] = "header"
    elif inject.startswith("query:"):
        auth["inject"] = "query"
    elif inject.startswith("env:"):
        auth["inject"] = "env"
    runtime_manifest = {
        "name": manifest.get("name") or name,
        "adapters": [{
            "id": "rest", "transport": "http", "url": base_url + rest.get("path", "/"),
            "method": str(rest.get("method") or "GET").upper(),
            "auth": auth,
            "compat": adapter_def.get("compat") or {"engines": ["opencode"]},
        }],
        "commands": [{
            "name": body.command, "adapters": ["rest"], "channels": ["rest"],
            "timeout": int(cmd.get("timeout") or 30),
        }],
        "credentials": {cred_key: {"inject": auth.get("inject") or "header"}},
    }
    t0 = time.monotonic()
    try:
        runner = PluginRunner(runtime_manifest)
        result = runner.run(body.command, body.args or {},
                            credentials={cred_key: secret})
    except (PluginRunnerError, TransportError) as e:
        _audit(name, body.command, "error", int((time.monotonic() - t0) * 1000),
               None, tk.get("session_key", ""), tk.get("repo_key", ""), str(e))
        raise HTTPException(502, detail={"code": 502, "message": f"插件执行失败: {e}"})
    except CallTimeout as e:
        _audit(name, body.command, "timeout", int((time.monotonic() - t0) * 1000),
               None, tk.get("session_key", ""), tk.get("repo_key", ""), str(e))
        raise HTTPException(504, detail={"code": 504, "message": f"插件执行超时: {e}"})

    _audit(name, body.command, result.outcome, result.duration_ms,
           result.exit_code, tk.get("session_key", ""), tk.get("repo_key", ""),
           result.error or "")

    out_text = result.output or ""
    payload: dict = {"ok": result.outcome == "ok",
                    "plugin": name, "command": body.command, "level": level,
                    "output": out_text,
                    "snapshot_committed": snapshot_committed}

    own_repo_name = str(tk.get("repo_key") or "").rsplit("/", 1)[-1].lower()
    if level == "read" and result.outcome == "ok" and out_text:
        parsed, filtered, claims = _filter_and_label(out_text, name, own_repo_name)
        if parsed is not None:
            payload["result"] = parsed
        payload["filtered"] = sorted(set(filtered))
        payload["claims"] = sorted(set(claims))
    if level == "write" and result.outcome == "ok":
        uris = []
        _collect_uris(body.args or {}, uris)
        try:
            data = json.loads(out_text)
            _collect_uris(data, uris)
        except Exception:
            pass
        uri_params = str((body.args or {}).get("to") or (body.args or {}).get("uri") or "")
        uris.extend(_URI_RE.findall(uri_params))
        if uris:
            _record_verified(sorted(set(uris)), name, body.evidence or "",
                             tk.get("repo_key", ""))
        payload["verified_uris"] = sorted(set(uris))

    if result.outcome != "ok":
        raise HTTPException(502, detail={
            "code": 502, "message": f"插件命令失败: {result.error}",
            "output": (result.output or "")[:2000]})
    return payload
