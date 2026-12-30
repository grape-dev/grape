from __future__ import annotations

import logging
import os
import threading
from typing import Any

from src.kernel.audit import contexts
from src.kernel.audit.contexts import current, defer_event, mark_explicit
from src.kernel.audit.eventing import (
    build_event, domain_of_module, fallback_operation_id, route_info,
)
from src.kernel.audit.kinds import classify
from src.kernel.audit.mask import mask_text
from src.kernel.audit.metrics import inc as _inc
from src.kernel.audit.middleware import AuditMiddleware, build_route_map
from src.kernel.audit.model import Actor, AuditEvent, Target
from src.kernel.audit.queue import SpoolAuditStore
from src.domains.mgmt.audit.store import AuditStore, missing_v2_columns

log = logging.getLogger("devops-bot")
_STORE: Any | None = None
_SPOOL_DIR = ""
_SECRET_WARNED = False


def _dialect(conn=None) -> str:
    from src.domains.mgmt.audit.serial import audit_dialect

    return audit_dialect(conn)


def _data_dir() -> str:
    explicit = (os.environ.get("GRAPE_AUDIT_SPOOL_DIR") or "").strip()
    if explicit:
        return explicit
    try:
        from src.kernel.config import DB_PATH

        return os.path.dirname(DB_PATH) or "."
    except Exception:
        return os.path.abspath(".")


def _default_spool_dir() -> str:
    return _SPOOL_DIR or os.path.join(_data_dir(), "audit_spool")


def _own_domain() -> str:
    try:
        from src.kernel.domain_topology import own_domain

        return own_domain() or ""
    except Exception:
        return ""


def _role() -> str:
    return (os.environ.get("GRAPE_PROCESS_ROLE") or "").strip().lower()


def _is_mgmt_process(role: str | None = None) -> bool:
    raw = (role or _role()).strip().lower()
    if raw in ("mgmt", "server"):
        return True
    if raw in ("event", "worker", "runtime", "insight"):
        return False
    return _own_domain() in ("mgmt", "")


def _trusted_proxies() -> frozenset[str]:
    try:
        from src.domains.mgmt.auth.client_ip import trusted_proxies

        return frozenset(trusted_proxies())
    except Exception:
        raw = (os.environ.get("TRUSTED_PROXY_IPS") or "").strip()
        return frozenset(x.strip() for x in raw.split(",") if x.strip())


def _hmac_secret(explicit: bytes | None = None) -> bytes | None:
    global _SECRET_WARNED
    if explicit is not None:
        return explicit
    raw = (os.environ.get("GRAPE_AUDIT_HMAC_SECRET") or "").strip()
    if not raw:
        if not _SECRET_WARNED:
            log.warning("audit: GRAPE_AUDIT_HMAC_SECRET 未配置，subject_ref 不落库（fail-closed）")
            _SECRET_WARNED = True
        return None
    return raw.encode("utf-8")


def _domain_from_scope(scope: dict) -> str:
    _route, _opid, module, _handler = route_info(scope)
    return domain_of_module(module) or _own_domain()


def _audit_token(scope: dict) -> str:
    headers = {k.decode("latin-1").lower(): v.decode("latin-1")
               for k, v in (scope.get("headers") or [])}
    auth = headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    private = headers.get("private-token", "")
    if private:
        return private.strip()
    raw = (scope.get("query_string") or b"").decode("latin-1")
    for pair in raw.split("&") if raw else []:
        key, _, value = pair.partition("=")
        if key == "access_token" and value:
            from urllib.parse import unquote_plus
            return unquote_plus(value)
    return ""


def _verified_actor(token: str, verifier, actor_type: str) -> Actor | None:
    try:
        info = verifier(token) or {}
        uid = str(info.get("user_id") or "")
        if uid:
            return Actor(id=uid, type=actor_type)
    except Exception as exc:
        log.warning("audit actor token verification failed (%s): %s", actor_type, type(exc).__name__)
    return None


def _actor_from_scope(scope: dict) -> Actor:
    state = (scope.get("state") or {}).get("grape_actor")
    if isinstance(state, dict) and state.get("id"):
        return Actor(id=str(state["id"]), type=str(state.get("type") or "user"))
    headers = {k.decode("latin-1").lower(): v.decode("latin-1")
               for k, v in (scope.get("headers") or [])}
    if headers.get("x-runtime-credential"):
        return Actor(id="", type="worker")
    token = _audit_token(scope)
    if not token:
        return Actor(id="", type="system")
    if token.startswith("rta_"):
        return Actor(id="", type="worker")
    if token.startswith(("tk_", "tko_", "grape_")):
        from src.kernel.auth_sdk.auth_token import (
            verify_api_token, verify_session_token, verify_takeover_token,
        )
        for prefix, verifier, actor_type in (
            ("tk_", verify_session_token, "session"),
            ("tko_", verify_takeover_token, "session"),
            ("grape_", verify_api_token, "api_key"),
        ):
            if token.startswith(prefix):
                actor = _verified_actor(token, verifier, actor_type)
                if actor:
                    return actor
                break
    try:
        from src.kernel.auth_sdk.jwt_utils import verify_access_token
        payload = verify_access_token(token) or {}
        if payload.get("sub"):
            role = payload.get("role")
            kind = "admin" if role in (1, "admin") else "user"
            return Actor(id=str(payload["sub"]), type=kind,
                         username=str(payload.get("username") or ""))
    except Exception as exc:
        log.warning("audit actor token verification failed (jwt): %s", type(exc).__name__)
    try:
        from src.domains.mgmt.user.db import validate_token
        uid = validate_token(token)
        if uid:
            return Actor(id=str(uid), type="session")
    except Exception as exc:
        log.warning("audit actor token verification failed (session): %s", type(exc).__name__)
    return Actor(id="", type="")


def _repo_from_scope(scope: dict) -> str:
    params = scope.get("path_params") or {}
    if params.get("owner") and params.get("repo"):
        owner, repo = str(params["owner"]), str(params["repo"])
        if "/" not in owner and "." not in owner:
            return f"{owner}/{repo}"
    raw = (scope.get("query_string") or b"").decode("latin-1")
    for pair in raw.split("&") if raw else []:
        k, _, v = pair.partition("=")
        if k in ("repo", "repo_key") and v:
            from urllib.parse import unquote_plus
            value = unquote_plus(v)
            if k == "repo_key" or "/" in value:
                return value
    return ""


def _on_audit_error(name: str, exc: Exception) -> None:
    _inc("errors", {"phase": name})
    log.warning(f"audit failure ({name}): {type(exc).__name__}: {exc}")


def _build_store(*, store: Any | None = None, hmac_secret: bytes | None = None,
                 spool_dir: str = "", ensure: bool = True, role: str | None = None,
                 force_mgmt: bool = False) -> Any:
    if store is not None:
        return store
    spool = spool_dir or _default_spool_dir()
    secret = _hmac_secret(hmac_secret)
    if force_mgmt or _is_mgmt_process(role):
        from src.domains.mgmt.auth import audit as mgmt_audit

        conn: Any = mgmt_audit.db
        lock: Any = getattr(mgmt_audit, "db_lock", None)
        actual_dialect = _dialect(mgmt_audit.db)
        if actual_dialect == "mysql":
            try:
                from src.domains.mgmt.audit.conn import DedicatedAuditConn

                conn = DedicatedAuditConn("mgmt")
                lock = threading.RLock()
            except Exception as exc:
                log.warning(
                    "audit dedicated connection unavailable, fallback to shared "
                    f"mgmt db_lock: {type(exc).__name__}: {exc}")
        store = AuditStore(
            conn,
            lock=lock,
            dialect=actual_dialect,
            hmac_secret=secret,
            spool_dir=spool,
            on_error=_on_audit_error,
        )
        if ensure:
            missing = missing_v2_columns(mgmt_audit.db, _dialect(mgmt_audit.db))
            if missing:
                log.warning(
                    f"audit_logs v2 columns missing ({len(missing)}): {','.join(missing)}; "
                    "continuing with legacy audit_logs schema")
            store.refresh()
            store.replay_spool()
        return store
    caller = (os.environ.get("GRAPE_SERVICE_NAME") or _role() or _own_domain() or "worker")
    return SpoolAuditStore(caller=caller, spool_dir=spool, on_error=_on_audit_error)


def install(app: Any, *, store: Any | None = None,
            hmac_secret: bytes | None = None, spool_dir: str = "",
            ensure: bool = True, role: str | None = None) -> Any:
    global _STORE, _SPOOL_DIR
    if getattr(app, "_grape_audit_installed", False):
        return _STORE
    _SPOOL_DIR = spool_dir or _default_spool_dir()
    writer = _build_store(store=store, hmac_secret=hmac_secret, spool_dir=spool_dir,
                          ensure=ensure, role=role)
    route_map = build_route_map(app)
    app.add_middleware(
        AuditMiddleware,
        writer=writer,
        route_map=route_map,
        actor_resolver=_actor_from_scope,
        repo_key_resolver=_repo_from_scope,
        domain_resolver=_domain_from_scope,
        trusted_proxies=_trusted_proxies(),
        on_error=_on_audit_error,
    )
    from src.kernel.audit.decorators import configure

    configure(writer, actor_resolver=_actor_from_scope,
              repo_key_resolver=_repo_from_scope,
              domain_resolver=_domain_from_scope,
              route_map=route_map,
              on_error=_on_audit_error)
    _STORE = writer
    app._grape_audit_installed = True
    return writer


def local_store() -> AuditStore:
    global _STORE
    if not isinstance(_STORE, AuditStore):
        _STORE = _build_store(force_mgmt=True)
    return _STORE


def drain_pending_queue() -> dict:
    from src.domains.mgmt.audit.queue import drain_once

    return drain_once(local_store(), _default_spool_dir())


def legacy_log_audit(event_type: str, user_id: Any = 0, operator_id: Any = 0,
                     ip: str = "", detail: dict | None = None, *,
                     operator_type: str = "") -> None:
    from src.domains.mgmt.auth import audit as mgmt_audit

    if event_type not in mgmt_audit.EVENT_TYPES:
        mgmt_audit.log.warning(f"Unknown audit event type: {event_type}")
        return
    failed = "fail" in event_type.lower() or event_type.endswith("_denied")
    outcome_status = 401 if failed else 200
    if isinstance(detail, dict):
        try:
            for _k in ("status_code", "http_status"):
                _c = int(detail.get(_k) or 0)
                if 400 <= _c < 600:
                    outcome_status, failed = _c, True
                    break
        except (TypeError, ValueError):
            pass
        if not failed:
            try:
                _c = int(detail.get("code") or 0)
                if 400 <= _c < 600:
                    outcome_status, failed = _c, True
            except (TypeError, ValueError):
                pass
        if not failed:
            _st = str(detail.get("status") or detail.get("result") or "").lower()
            _ec = str(detail.get("error_code") or "")
            if _st in ("error", "failed", "failure") or _ec:
                _c = 0
                try:
                    _c = int(detail.get("code") or 0)
                except (TypeError, ValueError):
                    pass
                outcome_status = _c if 400 <= _c < 600 else 502
                failed = True
        if not failed:
            _nested = detail.get("detail") or detail.get("resp")
            if isinstance(_nested, dict):
                try:
                    _c = int(_nested.get("code") or _nested.get("status_code") or 0)
                except (TypeError, ValueError):
                    _c = 0
                if 400 <= _c < 600:
                    outcome_status, failed = _c, True
                elif str(_nested.get("status") or "").lower() == "error" \
                        or _nested.get("error_code"):
                    outcome_status, failed = 502, True
    outcome = "failed" if failed else "success"
    ctx = current()
    actor_id = str(operator_id or user_id or "")
    actor_type = str(operator_type or "").strip()
    if not actor_type:
        actor_type = "system" if not actor_id else "user"
    scope = contexts.scope_var.get()
    if isinstance(detail, dict):
        detail_obj = dict(detail)
    elif detail is None:
        detail_obj = {}
    else:
        detail_obj = {"detail": mask_text(detail)}
    if scope is not None:
        actor = Actor(id=actor_id, type=actor_type)
        if not actor_id:
            resolved = _actor_from_scope(scope)
            if resolved.id:
                actor = resolved
        event = build_event(
            scope, method=str(scope.get("method") or ""),
            path=str(scope.get("path") or ""),
            status=outcome_status, error=bool(failed), duration_ms=0, event_type=event_type,
            actor=actor,
            subject_id=str(user_id or ""), detail=detail_obj,
            source="explicit", result=outcome, ip=ip, domain=_domain_from_scope(scope),
        )
    else:
        route = ctx["route"] or f"explicit/{event_type}"
        kind = classify("POST", route, event_type)
        event = AuditEvent(
            event_type=event_type,
            actor=Actor(id=actor_id, type=actor_type),
            subject_id=str(user_id or ""),
            target=Target(),
            result=outcome,
            status=outcome_status,
            detail=detail_obj,
            ip=ip or ctx["ip"],
            route=route,
            operation_id=ctx["operation_id"] or fallback_operation_id(kind, "POST", route),
            trace_id=ctx["trace_id"],
            span_id=ctx["span_id"],
            request_id=ctx["request_id"],
            source="explicit",
            domain=_own_domain(),
            op_type=kind,
        )
    try:
        if scope is not None and scope.get("_audit_capture") is not None:
            defer_event(ctx["request_id"], event)
        else:
            _default_store().write(event)
    except Exception as exc:
        mgmt_audit.log.warning(f"audit forward failed: {exc}")
        return
    if not failed:
        mark_explicit(event.request_id or None)


def _default_store() -> Any:
    global _STORE
    if _STORE is None:
        _STORE = _build_store()
    return _STORE


def set_store(store: Any) -> None:
    global _STORE
    _STORE = store
