from src.kernel.audit.decorators import audited
import hashlib
import os
import secrets
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from src.api.deps import require_admin
from src.domains.mgmt.schema_ddl import (
    INSTALL_HOST_DEFAULT_MAX_INSTANCES,
    INSTALL_HOST_DEFAULT_PLATFORM,
)
from src.kernel.config import log


def _env_conf(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)) or default)
    except (TypeError, ValueError):
        return default


router = APIRouter(tags=["install"])

_HOST_FRESH_SECONDS = 300
_DISPATCHED_RECLAIM_SECONDS = 4200
_PENDING_RECLAIM_SECONDS = _env_conf(
    "GRAPE_INSTALL_PENDING_RECLAIM_SECONDS", 6 * _HOST_FRESH_SECONDS)
_DEFAULT_MAX_INSTANCES = int(_env_conf(
    "GRAPE_INSTALL_HOST_DEFAULT_MAX_INSTANCES", INSTALL_HOST_DEFAULT_MAX_INSTANCES))
_MAX_INSTANCES_CEIL = 2147483647
_PULL_CRED_TYPE = "pull"

_INSTALL_POOL_ANCHOR = "_grape_mgmt_install_pool_total"
_install_pool_total = None
try:
    from src.domains.insight import public as _ins_pub
    from prometheus_client import Counter as _Pc
    _reg = _ins_pub.prometheus_registry()
    _install_pool_total = getattr(_reg, _INSTALL_POOL_ANCHOR, None)
    if _install_pool_total is None:
        _install_pool_total = _Pc(
            "grape_mgmt_install_pool_total",
            "install-pool machine install chain outcomes (issue #6237 A13)",
            ["action", "outcome"], registry=_reg)
        setattr(_reg, _INSTALL_POOL_ANCHOR, _install_pool_total)
except Exception as _e:
    _install_pool_total = None
    log.warning(f"install: install-pool counter unavailable: {type(_e).__name__}: {_e}")


def _pool_metrics(action: str, outcome: str) -> None:
    from src.kernel.otel import feature_span
    with feature_span("mgmt.install_pool.%s" % action, {
            "install.action": action, "install.outcome": outcome}):
        if _install_pool_total is not None:
            try:
                _install_pool_total.labels(action=action, outcome=outcome).inc()
            except Exception:
                log.warning("install: install-pool metric bump failed")


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def _norm_origin(value: str) -> str:
    raw = (value or "").strip()
    if not raw or len(raw) > 200:
        return ""
    if any(ch in raw for ch in " \t\r\n"):
        return ""
    try:
        from urllib.parse import urlsplit
        parts = urlsplit(raw)
    except Exception:
        return ""
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        return ""
    if parts.username or parts.password:
        return ""
    host = (parts.hostname or "").lower()
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return ""
    return f"{parts.scheme}://{host}:{port}"


def _server_config() -> dict:
    try:
        from src.kernel.config import read_server_config
        cfg = read_server_config() or {}
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def _origin_host(origin: str) -> str:
    try:
        from urllib.parse import urlsplit
        return (urlsplit(origin).hostname or "").lower()
    except Exception:
        return ""


def _host_is_ip(host: str) -> bool:
    import ipaddress
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _host_is_private(host: str) -> bool:
    import ipaddress
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local)


_DETECT_LOCAL_IPS = True
_PROBE_LOCAL_PORTS = True
_LAST_PROBES: list = []
_LAST_DECISION: tuple = ()
_LAST_REJECT_WARN: dict = {}


def _host_is_loopback(host: str) -> bool:
    if host in ("localhost", "::1", "0.0.0.0", "[::1]"):
        return True
    import ipaddress
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    import socket
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except Exception:
        return False


def _default_route_ipv4() -> str:
    import socket
    for target in ("8.8.8.8", "223.5.5.5", "1.1.1.1"):
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(0.2)
            sock.connect((target, 53))
            return str(sock.getsockname()[0] or "")
        except Exception as _e:
            log.debug(f"install: default-route probe via {target} failed: {_e}")
            continue
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception as _e:
                    log.debug(f"install: probe socket close failed: {_e}")
    return ""


def _local_private_ipv4() -> list:
    if not _DETECT_LOCAL_IPS:
        return []
    import ipaddress
    import socket
    cands = []
    primary = _default_route_ipv4()
    if primary:
        cands.append(primary)
    try:
        _h, _al, addrs = socket.gethostbyname_ex(socket.gethostname())
        cands += [str(a) for a in (addrs or [])]
    except Exception as _e:
        log.debug(f"install: gethostbyname_ex failed, fallback to default route only: {_e}")
    out = []
    for addr in cands:
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError as _e:
            log.debug(f"install: drop non-IP candidate {addr!r}: {_e}")
            continue
        if ip.version == 4 and ip.is_private and not ip.is_loopback and not ip.is_link_local \
                and addr not in out:
            out.append(addr)
    return out


def _primary_base(cfg: dict) -> str:
    for key in ("install_host_base_url", "server_base_url"):
        val = (cfg.get(key) or "").strip()
        if val:
            return val
    return ""


def _explicit_base_configured(cfg: dict) -> bool:
    """四个 install 键任一有非空白值 = 显式配置（与 `_primary_base` 同口径：
    纯空白不算，否则会抑制 meta 回落）。"""
    lst = cfg.get("install_host_base_urls")
    if isinstance(lst, str) and lst.strip():
        return True
    if isinstance(lst, (list, tuple)) and any(str(p).strip() for p in lst):
        return True
    return any((cfg.get(k) or "").strip() for k in
               ("install_host_base_url", "browser_callback_url", "server_base_url"))


def _fallback_base() -> str:
    """server-config.json 四个 install 键都未显式配置时的回落基址。

    与全仓统一口径同源（get_server_base_url()：meta.server_base_url >
    webhook_url 派生），不另造解析；回环地址对远端安装机不可达，视为未
    配置（Issue #6667：生产只配 meta 时白名单不再恒空）。
    """
    try:
        from src.domains.mgmt.user.db import get_server_base_url
        raw = (get_server_base_url() or "").strip()
    except Exception as e:
        log.warning(f"install: meta server_base_url unreadable, fallback empty: "
                    f"{type(e).__name__}: {e}")
        return ""
    if not raw:
        return ""
    base = _norm_origin(raw)
    if base and not _host_is_loopback(_origin_host(base)):
        return raw
    return ""


def _derived_internal_origins(cfg: dict, primary_raw: str) -> list:
    global _LAST_PROBES
    _LAST_PROBES = []
    base = _norm_origin(primary_raw)
    if not base:
        return []
    host = _origin_host(base)
    if not _host_is_ip(host) or _host_is_private(host):
        return []
    from urllib.parse import urlsplit
    parts = urlsplit(base)
    scheme, port = parts.scheme, parts.port or (443 if parts.scheme == "https" else 80)
    out = []
    cb = _norm_origin(cfg.get("browser_callback_url") or "")
    if cb and _host_is_private(_origin_host(cb)):
        out.append(cb)
        _LAST_PROBES.append((cb, "declared"))
    for addr in _local_private_ipv4():
        cand = f"{scheme}://{addr}:{port}"
        if _PROBE_LOCAL_PORTS and not _port_open(addr, port):
            _LAST_PROBES.append((cand, "unreachable-local"))
            continue
        _LAST_PROBES.append((cand, "ok" if _PROBE_LOCAL_PORTS else "unprobed"))
        if cand not in out:
            out.append(cand)
    return out


def _install_base_decision() -> "tuple[list, str]":
    global _LAST_DECISION
    cfg = _server_config()
    primary_raw = _primary_base(cfg)
    explicit = _explicit_base_configured(cfg)
    fallback = "" if explicit else _fallback_base()
    if not primary_raw and fallback:
        primary_raw = fallback
    allow_raw = []
    lst = cfg.get("install_host_base_urls")
    if isinstance(lst, str):
        allow_raw += [p for p in lst.split(",")]
    elif isinstance(lst, (list, tuple)):
        allow_raw += [str(p) for p in lst]
    for key in ("install_host_base_url", "browser_callback_url", "server_base_url"):
        if cfg.get(key):
            allow_raw.append(str(cfg[key]))
    if fallback:
        allow_raw.append(fallback)
    allow_raw += _derived_internal_origins(cfg, primary_raw)
    probes = list(_LAST_PROBES)
    allow = []
    for item in allow_raw:
        norm = _norm_origin(item)
        if norm and norm not in allow:
            allow.append(norm)
    primary = _norm_origin(primary_raw)
    if primary:
        phost = _origin_host(primary)
        kind = ("domain" if not _host_is_ip(phost)
                else ("private-ip" if _host_is_private(phost) else "public-ip"))
        internal = [u for u in allow if _host_is_private(_origin_host(u))] if kind == "public-ip" else []
        default = internal[0] if internal else primary_raw.strip().rstrip("/")
    else:
        kind = "unset"
        cb = (cfg.get("browser_callback_url") or "").strip().rstrip("/")
        default = cb or ""
    sig = (primary_raw, kind, tuple(allow), default)
    if kind == "unset":
        log.warning(f"install: base decision primary={primary_raw!r} kind=unset "
                    f"allowlist={allow} -> default={default!r}; no external base "
                    f"configured (install_host_base_urls / browser_callback_url / "
                    f"server_base_url / meta.server_base_url)")
    elif sig != _LAST_DECISION:
        log.info(f"install: base decision primary={primary_raw!r} kind={kind} "
                 f"allowlist={allow} probes={probes} -> default={default!r}")
    _LAST_DECISION = sig
    return allow, default


def _install_base_urls() -> list:
    return _install_base_decision()[0]


def _install_default_base() -> str:
    return _install_base_decision()[1]


def _server_base() -> str:
    return _install_default_base()


def _resolve_reported(reported: str, allowed: list) -> "tuple[str, str]":
    if not reported:
        return "", ""
    if reported in allowed:
        return reported, ""
    return "", (f"install: reported controller URL outside the allowlist, ignored: "
                f"{reported!r} (allowlist: {allowed})")


def _host_server_url(hid: str) -> str:
    from src.kernel.session_manager import db, db_lock
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT last_server_url FROM grape_t_install_hosts WHERE id=?", (hid,))
            row = c.fetchone()
        return (str(row[0]) if row and row[0] else "").strip()
    except Exception:
        return ""



def _mint_pull_credential(name: str, admin_user: dict) -> tuple[str, str, str]:
    owner = f"admin:{admin_user.get('username') or 'console'}"
    token = "rta_" + secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    from src.kernel.sandbox_uid import new_provider_uid
    uid = new_provider_uid()
    out: dict = {}
    done = False
    try:
        from src.kernel.domain_read import runtime_lib
        from src.kernel import cross_write
        _rt = runtime_lib(foreign_only=True)
        if _rt is not None:
            out.update(_rt.insert_runtime_credential(
                token_hash, name, "global", "", owner, "", "",
                cred_type=_PULL_CRED_TYPE, platform="", credential_uid=uid))
            done = True
    except Exception as e:
        log.warning(f"install: mint pull credential via lib failed: {e}")
    if not done:
        try:
            from src.domains.runtime import public as _rt_pub
            res = _rt_pub.insert_runtime_credential(
                token_hash, name, "global", "", owner, "", "",
                cred_type=_PULL_CRED_TYPE, platform="", credential_uid=uid)
        except Exception as e:
            raise HTTPException(status_code=500, detail={
                "code": 500, "message": f"机器凭据生成失败: {e}"})
        out.update(res)
    if out.get("action") == "duplicate":
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": f"凭据名称已存在（全局唯一）: {name}"})
    return uid, token, name


def _discard_minted_pull_credential(uid: str, cred_id: int) -> None:
    try:
        from src.domains.runtime import public as _rt_pub
        if cred_id:
            _rt_pub.delete_runtime_credential(str(cred_id))
        else:
            _rt_pub.exec_any("runtime_credential_delete_by_uid", (uid,))
    except Exception as e:
        log.error(f"install: rollback of minted credential uid={uid} failed: {e}")



def _host_row(hid: str) -> tuple | None:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, name, credential_id, max_instances, platform, enabled, "
                  "current_instances, last_install_at, last_error "
                  "FROM grape_t_install_hosts WHERE id=?", (hid,))
        return c.fetchone()


def _host_row_by_credential(credential_id: int) -> tuple | None:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, name, credential_id, max_instances, platform, enabled, "
                  "current_instances, last_install_at, last_error "
                  "FROM grape_t_install_hosts WHERE credential_id=?", (credential_id,))
        return c.fetchone()


def _parse_db_ts(raw: str) -> "float | None":
    import datetime as _dt

    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        ts = _dt.datetime.fromisoformat(raw)
    except ValueError:
        try:
            ts = _dt.datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    return ts.timestamp()


def _host_rows(hids, c) -> dict:
    ids = [h for h in dict.fromkeys(hids) if h]
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    c.execute("SELECT id, name, credential_id, max_instances, platform, enabled, "
              "current_instances, last_install_at, last_error "
              "FROM grape_t_install_hosts WHERE id IN (" + marks + ")", ids)
    return {r[0]: r for r in (c.fetchall() or [])}


def _host_cred_alive(row) -> bool:
    cred_id = row[2]
    try:
        from src.domains.runtime import public as _rt_pub
        c_row = _rt_pub.read_one_any("runtime_credential_status_seen_by_id", (cred_id,))
        if not c_row or str(c_row[0] or "").lower() != "active":
            return False
        seen = (str(c_row[1] or "")).strip()
        if not seen:
            return False
        ts = _parse_db_ts(seen)
        if ts is None:
            return False
        return (time.time() - ts) <= _HOST_FRESH_SECONDS
    except Exception as e:
        log.warning(f"install: host cred alive check failed (cred={cred_id}): {e}")
        return False


def _pick_install_host() -> dict:
    from src.kernel.bulk_read import reader
    with reader() as c:
        c.execute("SELECT id FROM grape_t_install_hosts WHERE enabled=1", ())
        ids = [r[0] for r in (c.fetchall() or [])]
    with reader() as c:
        rows = [r for r in _host_rows(ids, c).values()
                if r[5] and _host_cred_alive(r) and r[6] < r[3]]
    rows.sort(key=lambda r: (-(r[3] - r[6]), r[7] or ""))
    from src.kernel.session_manager import db, db_lock
    for row in rows:
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE grape_t_install_hosts SET current_instances=current_instances+1, "
                "last_install_at=? WHERE id=? AND current_instances < max_instances",
                (_now(), row[0]))
            db.commit()
            if c.rowcount == 1:
                return {"id": row[0], "name": row[1], "max_instances": row[3]}
    raise HTTPException(status_code=409, detail={
        "code": 409, "message": "安装机资源已满，请联系管理员"})


def _queue_install_record(owner_name: str, credential_id: int, token: str,
                          device_name: str = "") -> dict:
    from src.kernel.session_manager import db, db_lock
    from src.kernel.crypto import encrypt
    host = _pick_install_host()
    from src.kernel.id_gen import uuid7_str
    rid = uuid7_str()
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO grape_t_install_records "
                "(id, owner_name, host_id, credential_id, token_cipher, device_name, status, "
                "failure_reason, log_excerpt, dispatched_at, finished_at) "
                "VALUES (?,?,?,?,?,?,'pending','','','','')",
                (rid, owner_name or "", host["id"], credential_id, encrypt(token), device_name))
            db.commit()
    except Exception as e:
        try:
            with db_lock:
                c2 = db.cursor()
                c2.execute(
                    "UPDATE grape_t_install_hosts SET current_instances=current_instances-1 "
                    "WHERE id=? AND current_instances > 0", (host["id"],))
                db.commit()
            log.warning(f"install: queue insert failed, capacity released "
                        f"host={host['id']} reason={e}")
        except Exception as rb_e:
            log.error(f"install: capacity rollback FAILED host={host['id']} "
                      f"(manual current_instances fix required): {rb_e}")
        raise
    log.info(f"install: queued record={rid} host={host['id']} ({host['name']}) "
             f"credential={credential_id}")
    return {"record_id": rid, "host_id": host["id"], "host_name": host["name"]}



class InstallHostBody(BaseModel):
    name: str = ""
    max_instances: int = _DEFAULT_MAX_INSTANCES
    server_url: str = ""


@router.post("/api/admin/install-hosts", operation_id="admin_install_hosts_create",
             summary="Add an install host (mints the machine pull credential)",
             description="Creates a machine-pool host entry and mints a "
                         "machine-level pull credential (cred_type='pull', same "
                         "rta_ chain). The response contains the one-time "
                         "bootstrap command: run it ONCE on the target machine "
                         "(root). The token is shown only in this response.")
@audited
def create_install_host(body: InstallHostBody, user: dict = Depends(require_admin)):
    name = (body.name or "").strip() or f"install-host-{time.strftime('%Y%m%d%H%M%S')}"
    max_instances = int(body.max_instances)
    if max_instances < 1 or max_instances > _MAX_INSTANCES_CEIL:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": f"max_instances must be within 1..{_MAX_INSTANCES_CEIL}"})
    base = _server_base()
    if (body.server_url or "").strip():
        _want = _norm_origin(body.server_url)
        if not _want:
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": "server_url must be http(s)://host[:port] with no path"})
        _allowed = _install_base_urls()
        if _want not in _allowed:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": f"server_url not in the install allowlist; add it to "
                           f"install_host_base_urls first ({', '.join(_allowed)})"})
        base = _want
    if not base:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "no external controller base URL configured for the install "
                       "bootstrap command; set install_host_base_urls / "
                       "install_host_base_url / server_base_url in "
                       "configs/server-config.json, or meta.server_base_url"})
    uid, token, _ = _mint_pull_credential(name, user)
    cred_id = 0
    try:
        from src.domains.runtime import public as _rt_pub
        from src.kernel.id_gen import uuid7_str
        from src.kernel.session_manager import db, db_lock
        cred_id = _rt_pub.credential_id_by_uid_any(uid) or 0
        if not cred_id:
            raise HTTPException(status_code=500, detail={
                "code": 500, "message": "credential mint succeeded but uid lookup failed"})
        hid = uuid7_str()
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO grape_t_install_hosts "
                "(id, name, credential_id, max_instances, platform, "
                "last_install_at, last_error, last_server_url) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (hid, name, cred_id, max_instances, INSTALL_HOST_DEFAULT_PLATFORM, "", "", ""))
            db.commit()
    except Exception:
        from src.kernel.session_manager import db as _db
        try:
            _db.rollback()
        except Exception as e:
            log.warning(f"install: host insert rollback failed: {e}")
        _discard_minted_pull_credential(uid, cred_id)
        raise
    cmd = ""
    if base:
        cmd = (f"curl -fsSL {base}/api/runtime/install-pull | bash -s -- "
               f"--token {token} --server {base}")
    log.info(f"install: host created id={hid} name={name} credential_uid={uid} "
             f"server={base or ''} allowlist={_install_base_urls()}")
    try:
        from src.domains.mgmt.auth import audit as auth_audit
        auth_audit.log_audit("runtime_credential_issued",
                             user_id=int(user["id"]), operator_id=int(user["id"]),
                             detail={"action": "machine_pull_mint", "credential_uid": uid,
                                     "host_id": hid, "host_name": name, "cred_type": "pull"})
    except Exception as _ae:
        log.warning(f"install: machine credential mint audit failed: {_ae}")
    return {"id": hid, "name": name, "credential_uid": uid,
            "token": token,
            "server_url": base,
            "bootstrap_command": cmd,
            "note": "token shown once; the pull worker reports in within one poll "
                    "interval (30s) after bootstrap"}


@router.get("/api/admin/install-hosts", operation_id="admin_install_hosts_list",
            summary="List install hosts (online state joined from credentials)")
def list_install_hosts(user: dict = Depends(require_admin)):
    from src.kernel.bulk_read import reader
    with reader() as c:
        c.execute("SELECT id, name, credential_id, max_instances, platform, enabled, "
                  "current_instances, last_install_at, last_error, created_at "
                  "FROM grape_t_install_hosts ORDER BY id")
        rows = c.fetchall() or []
    keys = ("id", "name", "credential_id", "max_instances", "platform", "enabled",
            "current_instances", "last_install_at", "last_error", "created_at")
    from src.domains.runtime import public as _rt_pub
    hosts = []
    for r in rows:
        h = dict(zip(keys, r))
        try:
            c_row = _rt_pub.read_one_any("runtime_credential_status_seen_by_id",
                                          (h["credential_id"],))
            h["credential_status"] = (c_row[0] if c_row else "") or ""
            h["last_seen_at"] = (c_row[1] if c_row else "") or ""
            h["online"] = _host_cred_alive([h[k] for k in keys])
        except Exception as e:
            h["credential_status"], h["last_seen_at"], h["online"] = "", "", False
            log.warning(f"install: host cred join failed (host={h['id']}): {e}")
        hosts.append(h)
    return {"hosts": hosts}


class InstallHostUpdate(BaseModel):
    name: str = ""
    max_instances: int = 0
    enabled: int = -1


@router.put("/api/admin/install-hosts/{hid}", operation_id="admin_install_host_update",
            summary="Update an install host (name / capacity / enable)")
@audited
def update_install_host(hid: str, body: InstallHostUpdate,
                        user: dict = Depends(require_admin)):
    row = _host_row(hid)
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "host not found"})
    from src.kernel.session_manager import db, db_lock
    sets, vals, changes = [], [], []
    if (body.name or "").strip():
        sets.append("name=?"); vals.append(body.name.strip())
        changes.append(f"name {row[1]!r}->{body.name.strip()!r}")
    if body.max_instances:
        if body.max_instances < 1 or body.max_instances > _MAX_INSTANCES_CEIL:
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": f"max_instances must be within 1..{_MAX_INSTANCES_CEIL}"})
        if body.max_instances < row[6]:
            raise HTTPException(status_code=409, detail={
                "code": 409,
                "message": f"max_instances below current instances ({row[6]})"})
        sets.append("max_instances=?"); vals.append(body.max_instances)
        changes.append(f"max_instances {row[3]}->{body.max_instances}")
    if body.enabled in (0, 1):
        sets.append("enabled=?"); vals.append(body.enabled)
        changes.append(f"enabled {row[5]}->{body.enabled}")
    if sets:
        with db_lock:
            c = db.cursor()
            vals.append(hid)
            c.execute(f"UPDATE grape_t_install_hosts SET {', '.join(sets)} WHERE id=?",
                      tuple(vals))
            db.commit()
        log.info(f"install: host updated id={hid} name={row[1]} "
                 f"operator={user.get('username') or user.get('id') or ''} "
                 f"changes={'; '.join(changes)}")
        from src.domains.mgmt.auth.audit import log_audit
        try:
            log_audit("install_host_updated",
                      user_id=user.get("id") or 0,
                      operator_id=user.get("id") or 0,
                      detail={"hid": hid, "name": row[1],
                              "operator": user.get("username") or "",
                              "changes": "; ".join(changes)})
        except Exception as _ae:
            log.warning(f"install: host update audit failed: {_ae}")
    return {"ok": True, "host": _host_row(hid)}


@router.delete("/api/admin/install-hosts/{hid}", operation_id="admin_install_host_delete",
               summary="Remove an install host (revokes its machine credential)")
@audited
def delete_install_host(hid: str, user: dict = Depends(require_admin)):
    row = _host_row(hid)
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "host not found"})
    cred_id = row[2]
    from src.kernel.session_manager import db, db_lock
    from src.domains.runtime import public as _rt_pub
    _revoke_snap = None
    try:
        _revoke_snap = _rt_pub.runtime_credential_revoke_snapshot(cred_id)
    except Exception as e:
        log.warning(f"install: host delete tombstone snapshot failed (host={hid} cred={cred_id}): {e}")
    revoked = False
    try:
        _rt_pub.delete_runtime_credential(str(cred_id))
        revoked = True
    except Exception as e:
        log.warning(f"install: machine credential revoke failed (host={hid} cred={cred_id}): {e}")
    if revoked and _revoke_snap and _revoke_snap.get("token_hash"):
        try:
            from src.domains.insight.public import write_tombstone as _write_tb
            _write_tb(int(cred_id or 0), _revoke_snap["token_hash"],
                      name=_revoke_snap["name"], device_name=_revoke_snap["device_name"],
                      owner_name=_revoke_snap["owner_name"], org_id=_revoke_snap["org_id"],
                      scope=_revoke_snap["scope"], owner_id=_revoke_snap["owner_id"],
                      repo_key=_revoke_snap["repo_key"])
        except Exception as _tb_e:
            log.warning(f"install: host delete tombstone write failed "
                        f"(host={hid} cred={cred_id}): {_tb_e}")
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_install_hosts WHERE id=?", (hid,))
        db.commit()
    log.info(f"install: host removed id={hid} name={row[1]} credential_revoked={revoked}")
    try:
        from src.domains.mgmt.auth import audit as auth_audit
        auth_audit.log_audit("runtime_credential_revoked",
                             user_id=int(user["id"]), operator_id=int(user["id"]),
                             detail={"action": "machine_pull_revoke", "host_id": hid,
                                     "host_name": row[1], "cred_id": cred_id,
                                     "revoked": revoked})
    except Exception as _ae:
        log.warning(f"install: machine credential revoke audit failed: {_ae}")
    return {"ok": True, "credential_revoked": revoked}



def _require_pull_credential(request: Request) -> dict:
    token = (request.headers.get("Authorization", "") or "").replace("Bearer ", "").strip()
    from src.domains.runtime import public as _rt_pub
    _rej = _rt_pub.reject_pull_credential
    if not token or not token.startswith("rta_"):
        raise _rej(request, token, "bad_prefix")
    h = hashlib.sha256(token.encode()).hexdigest()
    row = _rt_pub.read_one_any("runtime_credential_scope_by_token", (h,))
    if not row:
        raise _rej(request, token, "not_found")
    cred_id = int(row[0] or 0)
    ctype = ""
    try:
        ctype_row = _rt_pub.read_one_any("runtime_credential_type_by_id", (cred_id,))
        ctype = ((ctype_row[0] if ctype_row else "") or "").lower()
    except Exception:
        ctype = ""
    if ctype != _PULL_CRED_TYPE:
        raise _rej(request, token, "wrong_type",
                   {"code": 401, "message": "not an install-host credential"})
    host = _host_row_by_credential(cred_id)
    if not host or not host[5]:
        raise _rej(request, token, "host_disabled",
                   {"code": 401, "message": "install host removed or disabled"})
    _uid_row = _rt_pub.read_one_any("runtime_credential_uid_by_id", (cred_id,))
    return {"credential_id": cred_id, "credential_uid": (_uid_row[0] if _uid_row else "") or "",
            "host": host}


def _reclaim_stale_records(c) -> int:

    def _age(ts: str) -> float:
        epoch = _parse_db_ts(ts)
        if epoch is None:
            return 1e9
        return time.time() - epoch

    c.execute("SELECT id, host_id, status, created_at, dispatched_at "
              "FROM grape_t_install_records "
              "WHERE status IN ('pending','dispatched')")
    _pending = c.fetchall() or []
    _hosts = _host_rows((r[1] for r in _pending if r[2] == "pending"), c)
    reclaimed = 0
    for rid, rhid, rstatus, created, dispatched in _pending:
        if rstatus == "dispatched":
            stale = _age(dispatched) > _DISPATCHED_RECLAIM_SECONDS
            reason = "reclaimed: dispatched but never reported (pull crash/timeout)"
        else:
            host = _hosts.get(rhid)
            stale = _age(created) > _PENDING_RECLAIM_SECONDS and (
                not host or not _host_cred_alive(host))
            reason = "reclaimed: install host dead/stale (credential not fresh)"
        if not stale:
            continue
        c.execute("UPDATE grape_t_install_records SET status='aborted', "
                  "failure_reason=?, finished_at=? WHERE id=? AND status=?",
                  (reason[:500], _now(), rid, rstatus))
        if c.rowcount == 1:
            c.execute("UPDATE grape_t_install_hosts SET current_instances="
                      "CASE WHEN current_instances > 0 THEN current_instances - 1 "
                      "ELSE 0 END, last_error=? WHERE id=?",
                      (reason[:500], rhid))
            reclaimed += 1
            log.info(f"install: record={rid} reclaimed ({reason}); slot released")
    _pool_metrics("reclaim", "released" if reclaimed else "none")
    return reclaimed


@router.get("/api/install/pending", operation_id="install_pending",
            summary="Pull-worker poll: claim one pending install task (pure claim)",
            description="Machine-side poll endpoint (machine rta_ auth). PURE claim "
                        "of one pending install task (status pending -> dispatched; "
                        "exactly one claimer wins) -- no heartbeat semantics: online "
                        "state/resources live in runtime_credentials via the worker "
                        "heartbeat chain (spec 2026-12-05 rulings 6/18). Returns the "
                        "task params (user token over HTTPS) or an idle response.")
def install_pending(ctx: dict = Depends(_require_pull_credential),
                    server_url: str = ""):
    from src.kernel.session_manager import db, db_lock
    hid = ctx["host"][0]
    _reported = _norm_origin(server_url)
    _allowed = _install_base_urls()
    host_server = ""
    with db_lock:
        c = db.cursor()
        _store, _warn = _resolve_reported(_reported, _allowed)
        if _warn:
            if _LAST_REJECT_WARN.get(hid) != _reported:
                log.warning(f"host {hid} {_warn}")
                _LAST_REJECT_WARN[hid] = _reported
        else:
            _LAST_REJECT_WARN.pop(hid, None)
        if _store:
            c.execute("UPDATE grape_t_install_hosts SET last_server_url=? WHERE id=?",
                      (_store, hid))
        try:
            c.execute("SELECT last_server_url FROM grape_t_install_hosts WHERE id=?", (hid,))
            _row = c.fetchone()
            host_server = (str(_row[0]) if _row and _row[0] else "").strip()
        except Exception:
            host_server = ""
        _reclaim_stale_records(c)
        c.execute("SELECT id, owner_name, credential_id, token_cipher, device_name "
                  "FROM grape_t_install_records WHERE host_id=? AND status='pending' "
                  "ORDER BY id LIMIT 1", (hid,))
        row = c.fetchone()
        task = None
        if row:
            c.execute("UPDATE grape_t_install_records SET status='dispatched', "
                      "dispatched_at=? WHERE id=? AND status='pending'", (_now(), row[0]))
            if c.rowcount == 1:
                task = row
        db.commit()
    if not task:
        _pool_metrics("claim", "idle")
        return {"task": None}
    _pool_metrics("claim", "won")
    from src.kernel.crypto import decrypt
    try:
        token = decrypt(task[3] or "")
    except Exception as e:
        log.error(f"install: token decrypt failed (record={task[0]}): {e}")
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE grape_t_install_records SET status='failed', "
                      "failure_reason=?, finished_at=? WHERE id=?",
                      (f"controller-side token decrypt failed: {e}"[:500],
                       _now(), task[0]))
            c.execute("UPDATE grape_t_install_hosts SET current_instances="
                      "CASE WHEN current_instances > 0 THEN current_instances - 1 "
                      "ELSE 0 END, last_error=? WHERE id=?",
                      ("controller-side token decrypt failed"[:500], hid))
            db.commit()
        raise HTTPException(status_code=500, detail={
            "code": 500, "message": "install record token undecryptable (record "
                                    f"{task[0]}); marked failed, slot released"})
    server = host_server or _server_base()
    from src.domains.runtime import public as _rt_pub
    _uid = ""
    try:
        _uid_row = _rt_pub.read_one_any("runtime_credential_uid_by_id", (task[2],))
        _uid = (_uid_row[0] if _uid_row else "") or ""
    except Exception as e:
        log.warning(f"install: uid lookup failed (record={task[0]} cred={task[2]}): {e}")
    log.info(f"install: record={task[0]} claimed by host={hid} user={task[1]} "
             f"user_cred_uid={_uid} server={server}")
    return {"task": {
        "record_id": task[0],
        "owner_name": task[1],
        "credential_uid": _uid,
        "token": token,
        "server": server,
        "device_name": task[4] or "",
        "root": True,
    }}


class InstallReportBody(BaseModel):
    record_id: str
    status: str = ""
    exit_code: int = 0
    log_lines: list = []
    failure_reason: str = ""


@router.post("/api/install/report", operation_id="install_report",
             summary="Pull-worker report: install result writeback")
@audited
def install_report(body: InstallReportBody,
                   ctx: dict = Depends(_require_pull_credential)):
    status = (body.status or "").strip().lower()
    if status not in ("succeeded", "failed"):
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "status must be succeeded|failed"})
    from src.kernel.session_manager import db, db_lock
    hid = ctx["host"][0]
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, status, host_id FROM grape_t_install_records WHERE id=?",
                  (body.record_id,))
        rec = c.fetchone()
        if not rec or rec[2] != hid:
            raise HTTPException(status_code=404, detail={
                "code": 404, "message": "install record not found for this host"})
        excerpt = "\n".join(str(ln) for ln in (body.log_lines or [])[:60])
        c.execute(
            "UPDATE grape_t_install_records SET status=?, exit_code=?, "
            "failure_reason=?, log_excerpt=?, finished_at=? "
            "WHERE id=? AND status='dispatched'",
            (status, body.exit_code, (body.failure_reason or "")[:500], excerpt,
             _now(), body.record_id))
        if c.rowcount == 0:
            log.warning(f"install: report ignored record={body.record_id} "
                        f"report_status={status} db_status={rec[1]} host={hid}")
            db.commit()
            return {"ok": True}
        db.commit()
        if status in ("succeeded", "failed"):
            if status == "failed":
                c.execute("UPDATE grape_t_install_hosts SET current_instances="
                          "CASE WHEN current_instances > 0 THEN current_instances - 1 "
                          "ELSE 0 END, last_error=? WHERE id=?",
                          ((body.failure_reason or "")[:500], hid))
            else:
                c.execute("UPDATE grape_t_install_hosts SET last_install_at=? "
                          "WHERE id=?", (_now(), hid))
            db.commit()
    _pool_metrics("report", status)
    log.info(f"install: report record={body.record_id} status={status} "
             f"exit={body.exit_code} host={hid}")
    return {"ok": True}



def install_pool_available() -> bool:
    from src.kernel.bulk_read import reader
    try:
        with reader() as c:
            c.execute("SELECT id FROM grape_t_install_hosts WHERE enabled=1", ())
            ids = [r[0] for r in (c.fetchall() or [])]
        for i in ids:
            r = _host_row(i)
            if r and r[5] and r[6] < r[3] and _host_cred_alive(r):
                return True
        return False
    except Exception as e:
        log.warning(f"install: pool availability check failed: {e}")
        return False


__all__ = ["router", "install_pool_available", "_queue_install_record",
           "_pick_install_host", "_mint_pull_credential"]
