from src.kernel.audit.decorators import audited

import json, asyncio, tempfile, os, threading, time
from dataclasses import dataclass

from src.kernel.config import WORKSPACE_DIR, CHAT_CWD_BASE, log

from src.kernel.prompt_builder import build_general_chat_prompt, resolve_task_server_env

def _get_acc(username: str):
    from src.domains.mgmt import public as _mgmt_acc
    return _mgmt_acc.grape_account_by_username(username)

from src.kernel.token_service import is_auth_401_error

def _get_chat_cwd(user_id: int, repo_key: str, conv_id: str) -> str:
    from src.kernel.repo_key import workspace_repo_dir
    path = os.path.join(workspace_repo_dir(repo_key or ""),
                        "chat", str(user_id), conv_id)
    os.makedirs(path, exist_ok=True)
    return path

_CHAT_AGENT_SEMAPHORE = threading.Semaphore(20)

def _engine_aware_session_gate(cfg: dict, runtime_session_id: str) -> tuple:
    from src.domains.runtime.engine.instances import canonical_engine
    _sid_engine = canonical_engine((cfg.get("backend") or "").strip().lower())
    if _sid_engine == "aishell-dsh":
        return runtime_session_id, bool(runtime_session_id)
    if _sid_engine == "dsh":
        return "", False
    if runtime_session_id and not runtime_session_id.startswith("ses_"):
        runtime_session_id = ""
    return runtime_session_id, bool(runtime_session_id.startswith("ses_"))

from fastapi import APIRouter, HTTPException, Depends, Query, Request

from fastapi.responses import StreamingResponse

from pydantic import BaseModel

from src.api.deps import (
    check_repo_access, extract_api_token, get_current_user_or_api_key,
    require_no_session_token)


from src.domains.mgmt import public as mgmt_public
from src.domains.runtime import public as _rt

from src.kernel.session_manager import (
    create_conversation, get_user_conversations, get_conversation,
    ConversationDuplicateUnresolved,
    get_conversation_by_repo_issue_type,
    add_message, get_messages, touch_conversation, update_conversation,
    soft_delete_conversation, has_deleted_task_conversation,
    get_chat_config as _get_chat_config,
    set_chat_config as _set_chat_config,
    mark_task_processing_by_conversation,
    get_message, recall_message, recall_agent_replies_by_task, is_task_recalled,
    get_task_stop_state, is_task_stopped, mark_task_stopped,
    conversation_issue_id,
    GEN_STATUS_DONE, GEN_STATUS_FAILED, GEN_STATUS_STOPPED,
)

router = APIRouter(prefix="/api/chat", tags=["chat"])


def _chat_local_direct_blocked(rid, credential_id=None) -> bool:
    from src.domains.runtime.engine.engine_select import disable_recognize_local_engine
    if not disable_recognize_local_engine():
        return False
    try:
        if credential_id is None:
            from src.domains.runtime.engine.service import runtime_credential_id
            credential_id = runtime_credential_id(rid)
        return (credential_id or 0) == 0
    except Exception as e:
        log.warning(f"chat local-direct guard failed closed (rid={rid}): "
                    f"{type(e).__name__}: {e}")
        return True


def _raise_local_direct_disabled() -> None:
    raise HTTPException(status_code=403, detail={
        "code": 403,
        "message": "本机直连引擎已禁用，请在 Agent 配置中绑定远端引擎",
    })

from src.domains.runtime.public import CHAT_ENGINE_UNAVAILABLE_REPLY

def _orphan_timeout_secs() -> float:
    raw = os.environ.get("GRAPE_CHAT_ORPHAN_TURN_TIMEOUT_SECS", "")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 30 * 60.0
    return value if value > 0 else 30 * 60.0


ORPHAN_TURN_TIMEOUT_SECS = 30 * 60.0


def _turn_age_secs(created_at: str) -> float | None:
    try:
        from src.domains.runtime.engine.health import parse_dt
        import time as _t
        ts = parse_dt(str(created_at or ""))
        if ts is None:
            return None
        age = _t.time() - ts
        return age if age >= 0 else None
    except Exception:
        return None


@dataclass(frozen=True)
class ChatDispatchTarget:
    backend: str = ""
    runtime_id: int = 0
    kind: str = ""
    error_code: str = ""
    error: str = ""
    reason: str = ""
    retryable: bool = False

    @property
    def rejected(self) -> bool:
        return bool(self.error)


def _failure_receipt(message: str, error_code: str, conversation_id: str, *,
                     task_id: str | None = None, reply: bool = False,
                     error_field: bool = False, message_field: bool = False,
                     reason: str = "", retryable: bool = False) -> dict:
    receipt = {"conversation_id": conversation_id, "status": "error",
               "error_code": error_code}
    if task_id is not None:
        receipt["task_id"] = task_id
    if reply:
        receipt["reply"] = message
    if error_field:
        receipt["error"] = message
    if message_field:
        receipt["message"] = message
    if reason:
        receipt["reason"] = reason
    if retryable:
        receipt["retryable"] = True
    return receipt


def _dispatch_rejection_receipt(target: ChatDispatchTarget, conversation_id: str, *,
                                task_id: str | None = None, reply: bool = False,
                                error_field: bool = False) -> dict:
    receipt = _failure_receipt(
        target.error, target.error_code, conversation_id, task_id=task_id,
        reply=reply, error_field=error_field, reason=target.reason,
        retryable=target.retryable)
    receipt["engine_guide"] = True
    return receipt


def _dispatch_rejection_event(target: ChatDispatchTarget, conversation_id: str) -> dict:
    return {"type": "done", "text": target.error, "conversation_id": conversation_id,
            "error_code": target.error_code, "retryable": bool(target.retryable),
            "engine_guide": True}


def _sse_response(evt: dict) -> StreamingResponse:
    return StreamingResponse(
        iter([f"data: {json.dumps(evt)}\n\n"]),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _sse_error_event(message: str, error_code: str, conversation_id: str) -> dict:
    return {"type": "error", "text": message, "conversation_id": conversation_id,
            "error_code": error_code}


_CHAT_ENQUEUE_EMPTY_REPLY = "⚠️ 任务派发失败：未创建任务记录，请稍后重试"


def _enqueue_failure_text(exc: Exception | None = None) -> str:
    if exc is None:
        return _CHAT_ENQUEUE_EMPTY_REPLY
    return f"⚠️ 任务派发失败：{str(exc)[:200]}"


def _record_enqueue_failure(conv_id: str, message: str, *, task_id: str | None = None,
                            plugins=None, log_ctx: str = "") -> None:
    add_message(conv_id, "agent", message, task_id=task_id, generate_status=3, plugins=plugins)
    log.warning(f"{log_ctx}: conv={conv_id}: {message}")


def _chat_private_repo_reject(backend_name: str, repo_key: str, user: dict,
                              rid: int, kind: str, issue_id: str = "") -> ChatDispatchTarget | None:
    if not repo_key:
        return None
    from src.domains.runtime.engine.repo_dispatch_policy import (
        private_repo_chat_dispatch_reason,
    )
    reason = private_repo_chat_dispatch_reason(
        repo_key, agent_type="chat", user_id=int(user.get("id") or 0),
        engine_id=int(rid or 0), kind=kind, issue_id=issue_id)
    if not reason:
        return None
    return ChatDispatchTarget(
        backend=backend_name, runtime_id=int(rid or 0),
        error_code="PRIVATE_REPO_NO_DEDICATED_ENGINE", reason=reason,
        error=(f"⚠️ 私有仓库 {repo_key} 禁止本机直跑/未授权派发，"
               f"仅允许 Loop 绑定的专属 workagent 执行（reason_code={reason}）"))


def _chat_guard_private_dispatch(target: ChatDispatchTarget, repo_key: str,
                                 user: dict, guard_kind: str, issue_id: str):
    reject = _chat_private_repo_reject(
        target.backend, repo_key, user, target.runtime_id, guard_kind, issue_id)
    return reject if reject is not None else target


def _resolve_chat_dispatch_unchecked(cfg: dict, user: dict, repo_key: str):
    from src.domains.runtime.engine.service import (
        EXEC_MODE_DIRECT, runtime_credential_id, runtime_execution_kind)

    backend_name = str(cfg.get("backend") or "")
    cfg_reason = str(cfg.get("reason") or "")
    if cfg.get("bound") is False:
        code = "no_usable_engine" if cfg_reason == "engine_missing" else "chat_config_unbound"
        return ChatDispatchTarget(
            backend=backend_name, error_code=code, error=CHAT_ENGINE_UNAVAILABLE_REPLY,
            reason=cfg_reason or "unbound"), "", False
    if not backend_name:
        return ChatDispatchTarget(
            error_code="chat_config_unbound", error=CHAT_ENGINE_UNAVAILABLE_REPLY,
            reason=cfg_reason or "unbound"), "", False

    rid = int(cfg.get("runtime_id") or 0)
    _cfg_uid = cfg.get("engine_uid") or ""
    if _cfg_uid and rid:
        try:
            from src.domains.mgmt.public import get_runtime_id_by_engine_uid
            rid = int(get_runtime_id_by_engine_uid(_cfg_uid) or rid)
        except Exception as e:
            log.warning(f"chat dispatch: get_runtime_id_by_engine_uid failed "
                        f"for uid={_cfg_uid}: {e}")
    if not rid:
        try:
            from src.domains.runtime.engine.engine_select import resolve_chat_engine
            rid = int(resolve_chat_engine(user.get("id") or 0, user.get("username") or "",
                                           repo_key, "chat") or 0)
        except Exception as e:
            log.warning(f"chat dispatch: resolve_chat_engine failed "
                        f"for repo={repo_key}: {e}")
            rid = 0
    if not rid:
        return ChatDispatchTarget(
            backend=backend_name, error_code="no_usable_engine",
            error=CHAT_ENGINE_UNAVAILABLE_REPLY), "", False

    cid = int(runtime_credential_id(rid) or 0)
    kind = runtime_execution_kind(rid, credential_id=cid)
    if cid == 0:
        if kind != EXEC_MODE_DIRECT and backend_name:
            from src.kernel.session_manager import _resolve_chat_runtime_id
            alt = int(_resolve_chat_runtime_id(backend_name) or 0)
            if alt:
                rid = alt
                cid = int(runtime_credential_id(rid) or 0)
                kind = runtime_execution_kind(rid, credential_id=cid)
        if cid == 0:
            if kind == EXEC_MODE_DIRECT:
                return ChatDispatchTarget(
                    backend=backend_name, runtime_id=rid, kind=kind), kind, False
            return ChatDispatchTarget(
                backend=backend_name, runtime_id=rid, error_code="no_remote_engine",
                error="⚠️ 未配置远端引擎，任务会话需先在 Agent 配置中绑定远端引擎"), kind, False

    if (runtime_credential_id(rid) or 0) != 0:
        from src.domains.runtime.engine.service import _remote_runtime_ready
        if not _remote_runtime_ready(rid) and backend_name:
            from src.kernel.session_manager import _resolve_chat_runtime_id
            alt = int(_resolve_chat_runtime_id(backend_name) or 0)
            if alt and _remote_runtime_ready(alt):
                rid = alt
                cid = int(runtime_credential_id(rid) or 0)
                kind = runtime_execution_kind(rid, credential_id=cid)
    if (runtime_credential_id(rid) or 0) == 0:
        _guard_kind = runtime_execution_kind(rid, credential_id=0)
        return ChatDispatchTarget(
            backend=backend_name, runtime_id=rid, error_code="no_remote_engine",
            error="⚠️ 未配置远端引擎，任务会话需先在 Agent 配置中绑定远端引擎"), _guard_kind, False
    kind = runtime_execution_kind(rid, credential_id=runtime_credential_id(rid))
    return ChatDispatchTarget(
        backend=backend_name, runtime_id=rid, kind=kind), kind, True


def _resolve_chat_dispatch_target(cfg: dict, user: dict, repo_key: str,
                                  issue_id: str = "") -> ChatDispatchTarget:
    from src.domains.runtime.engine.service import chat_target_claimable_reason
    target, guard_kind, check_unclaim = _resolve_chat_dispatch_unchecked(
        cfg, user, repo_key)
    guarded = _chat_guard_private_dispatch(
        target, repo_key, user, guard_kind, issue_id)
    if guarded is not target:
        return guarded
    if check_unclaim:
        unclaim = chat_target_claimable_reason(target.runtime_id)
        if unclaim:
            log.warning(f"Chat send rejected: runtime={target.runtime_id} unclaimable "
                        f"reason={unclaim}")
            return ChatDispatchTarget(
                backend=target.backend, runtime_id=target.runtime_id,
                error_code="ENGINE_UNCLAIMABLE", reason=unclaim, retryable=True,
                error="⚠️ 目标引擎当前不可认领任务，请稍后重试或到 Agent Runtimes 页检查引擎状态")
    return target


class ChatMessage(BaseModel):
    message: str
    repo_key: str = ""
    conversation_id: str = ""
    image_data: str = ""
    video_data: str = ""
    file_data: str = ""
    plugins: list[str] | None = None

class FeedbackBody(BaseModel):
    seq: int
    feedback_type: str = "create_issue"
    comment: str = ""


def _normalize_plugins(raw) -> list[str]:
    out: list[str] = []
    for p in raw or []:
        if isinstance(p, str):
            name = p.strip()
            if name and name not in out:
                out.append(name)
    return out


def _resolve_effective_plugins(body_plugins, cfg: dict) -> list[str]:
    if body_plugins is None:
        return _normalize_plugins((cfg or {}).get("plugins") or [])
    return _normalize_plugins(body_plugins)


def _validate_plugins(plugins, repo_key: str = "") -> list[str]:
    if not plugins:
        return []
    try:
        from src.domains.runtime.engine.plugin_state import missing_plugin_names
        missing = missing_plugin_names(plugins)
    except Exception as _e:
        log.warning(f"Chat plugins validation unavailable: {_e}")
        return []
    if missing:
        log.warning(f"Chat submit: plugins not found (soft ref, not blocking): {missing} "
                    f"repo={repo_key}")
    return missing

_ANALYZE_IMAGE_MAX_BYTES = max(1, int(
    os.environ.get("GRAPE_CHAT_ANALYZE_IMAGE_MAX_BYTES", str(10 * 1024 * 1024))))
_ANALYZE_IMAGE_TIMEOUT_SEC = max(1.0, float(
    os.environ.get("GRAPE_CHAT_ANALYZE_IMAGE_TIMEOUT_SEC", "10.0")))
_ANALYZE_IMAGE_ALLOWED_SUFFIXES = (".myhuaweicloud.com",)


def _safe_env_int(name, default=0):
    try:
        return int(os.environ.get(name, str(default)))
    except (ValueError, TypeError):
        return default


def _safe_env_float(name, default=0.0):
    try:
        return float(os.environ.get(name, str(default)))
    except (ValueError, TypeError):
        return default


_ANALYZE_IMAGE_RATE_LIMIT = _safe_env_int("GRAPE_CHAT_ANALYZE_IMAGE_RATE_LIMIT", 0)
_ANALYZE_IMAGE_RATE_WINDOW_SEC = _safe_env_float("GRAPE_CHAT_ANALYZE_IMAGE_RATE_WINDOW_SEC", 0.0)
_ANALYZE_RATE_LOCK = threading.Lock()
_ANALYZE_RATE_WINDOWS = {}
_ANALYZE_RATE_MAX_KEYS = _safe_env_int("GRAPE_CHAT_ANALYZE_RATE_MAX_KEYS", 0)
_THUMB_CACHE_LOCK = threading.Lock()
_THUMB_CACHE = {}
_THUMB_CACHE_MAX = _safe_env_int("GRAPE_CHAT_THUMB_CACHE_MAX", 0)
_LIVE_CONV_CACHE_LOCK = threading.Lock()
_LIVE_CONV_CACHE = {}
_LIVE_CONV_CACHE_TTL_SEC = _safe_env_float("GRAPE_CHAT_LIVE_CONV_CACHE_TTL_SEC", 0.0)
_LIVE_CONV_CACHE_MAX = _safe_env_int("GRAPE_CHAT_LIVE_CONV_CACHE_MAX", 0)


class _AnalyzeImageError(Exception):

    def __init__(self, code: str):
        self.code = str(code)
        super().__init__(self.code)


def _analyze_image_allowed_hosts() -> set:
    _allowed_hosts = set()
    try:
        from src.domains.runtime.vcs.platform_card import (
            list_vcs_platforms as _lvp, get_platform_card as _gpc)
        for _p in _lvp():
            _c = _gpc(_p)
            if _c is None:
                continue
            if getattr(_c, "host", ""):
                _allowed_hosts.add(str(_c.host).strip().rstrip(".").lower())
            _ib = (getattr(_c, "user_images_base", "") or "").strip()
            if _ib:
                from urllib.parse import urlparse as _urlparse
                _h = _urlparse(_ib).hostname
                if _h:
                    _allowed_hosts.add(str(_h).strip().rstrip(".").lower())
    except Exception as _e:
        log.warning(f"analyze-image: platform card allowlist unavailable: {_e}")
    return _allowed_hosts


def _host_allowed_for_analyze(host: str) -> bool:
    name = str(host or "").strip().rstrip(".").lower()
    if not name:
        return False
    allowed = _analyze_image_allowed_hosts()
    if name in allowed or any(name == h or name.endswith("." + h) for h in allowed):
        return True
    return any(name.endswith(s) for s in _ANALYZE_IMAGE_ALLOWED_SUFFIXES)


def _enforce_analyze_image_rate_limit(request: Request, user: dict) -> None:
    if (_ANALYZE_IMAGE_RATE_LIMIT <= 0
            or _ANALYZE_IMAGE_RATE_WINDOW_SEC <= 0
            or _ANALYZE_RATE_MAX_KEYS <= 0):
        return
    from src.kernel.rate_limit import consume_sliding_window
    limit = int(_ANALYZE_IMAGE_RATE_LIMIT)
    window = float(_ANALYZE_IMAGE_RATE_WINDOW_SEC)
    ip = mgmt_public.get_client_ip(request) or "unknown"
    keys = [f"user:{user.get('id')}", f"ip:{ip}"]
    allowed, retry_after = consume_sliding_window(
        keys, limit=limit, window=window, store=_ANALYZE_RATE_WINDOWS,
        lock=_ANALYZE_RATE_LOCK, max_keys=_ANALYZE_RATE_MAX_KEYS)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail={"code": 429, "message": "too many requests"},
            headers={"Retry-After": str(retry_after)})


def _detect_image_suffix(data: bytes):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return ".gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def _download_analyze_image(url: str) -> tuple:
    from urllib.parse import urlparse as _urlparse
    from src.kernel import endpoint_guard as _eg
    from src.kernel import endpoint_guard_metrics as _guard_metrics
    from src.kernel.bounded_download import BoundedDownloadError, fetch_bounded_url
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile

    raw = str(url or "").strip()
    with feature_span("outbound_guard.chat_analyze_image.download", {
            "feature": "chat_analyze_image", "operation": "download"}) as span, \
         feature_profile({"feature": "chat_analyze_image", "operation": "download"}):
        try:
            _eg.validate_endpoint_url(raw, allow_http=True, require_public=False)
        except _eg.EndpointGuardError as e:
            _guard_metrics.record(
                "chat_analyze_image", "download", "blocked", e.code)
            if span is not None:
                span.set_attribute("guard.outcome", "blocked")
                span.set_attribute("guard.reason", e.code)
            log.warning(f"analyze-image: url rejected reason={e.code}")
            raise _AnalyzeImageError("invalid url") from None

        host = (_urlparse(raw).hostname or "").lower()
        if not _host_allowed_for_analyze(host):
            _guard_metrics.record(
                "chat_analyze_image", "download", "blocked", "host_not_allowed")
            if span is not None:
                span.set_attribute("guard.outcome", "blocked")
                span.set_attribute("guard.reason", "host_not_allowed")
            raise _AnalyzeImageError("domain not allowed")

        try:
            data = fetch_bounded_url(
                raw,
                feature="chat_analyze_image",
                max_bytes=int(_ANALYZE_IMAGE_MAX_BYTES),
                timeout=_ANALYZE_IMAGE_TIMEOUT_SEC,
                user_agent="grape-chat-analyze-image/1.0",
                resolve_kwargs={"allow_http": True, "allow_private": False,
                                "allowed_hosts": ()},
                clamp_timeout=True,
                log_prefix="analyze-image",
                allowed_log="download allowed",
                validator=lambda payload: (
                    None if _detect_image_suffix(payload) else "invalid_image"),
                span=span,
            )
        except BoundedDownloadError as e:
            if e.reason == "too_large":
                raise _AnalyzeImageError("image too large") from None
            if e.outcome == "blocked":
                raise _AnalyzeImageError("download blocked") from None
            if e.reason == "invalid_image":
                raise _AnalyzeImageError("invalid image") from None
            raise _AnalyzeImageError("download failed") from None
        return data, _detect_image_suffix(data)


def _understand_image_path(path: str) -> str:
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location("image_understanding",
        os.path.join(os.path.dirname(__file__), "..", "agents", "image_understanding.py"))
    _mod = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    return _mod.understand_image(path)


def _strip_analyze_image_access_token(raw_url: str, tokens) -> str:
    import re as _re
    from urllib.parse import unquote_plus as _unquote_plus
    active = {t for t in tokens if t}
    if not raw_url or not active:
        return raw_url
    parts = _re.split(r"(%26|%3F|&|\?)", raw_url, flags=_re.IGNORECASE)
    out = parts[0]
    pending_query_sep = False
    for idx in range(1, len(parts), 2):
        delim = parts[idx]
        seg = parts[idx + 1] if idx + 1 < len(parts) else ""
        decoded = _unquote_plus(seg)
        key, sep, val = decoded.partition("=")
        is_token = (bool(sep) and key.strip() == "access_token"
                    and val.strip() in active)
        is_query_start = delim.lower() in ("?", "%3f")
        if is_token:
            if is_query_start:
                pending_query_sep = True
            continue
        if pending_query_sep:
            if is_query_start:
                pending_query_sep = False
            else:
                delim = "?" if delim == "&" else (
                    "%3F" if delim.lower() == "%26" else delim)
                pending_query_sep = False
        out += delim + seg
    return out


@router.get("/analyze-image",
            operation_id="chat_analyze_image",
            summary="Analyze image",
            description="Downloads and describes an allow-listed remote image for chat input.",
            responses={
                200: {
                    "description": "Image analyzed successfully",
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "url": {"type": "string"},
                                    "description": {"type": "string"},
                                },
                                "required": ["url", "description"],
                            },
                        },
                    },
                },
                400: {"description": "Invalid url parameter"},
                403: {"description": "Domain not allowed"},
                413: {"description": "Image too large"},
                422: {"description": "Missing or invalid url parameter"},
                429: {"description": "Rate limit exceeded"},
                502: {"description": "Download failed"},
            })
def analyze_image(request: Request,
                  url: str = Query(..., description="Remote image URL to analyze"),
                  user: dict = Depends(get_current_user_or_api_key)):
    _enforce_analyze_image_rate_limit(request, user)

    raw_qs = request.url.query
    if raw_qs.startswith("url="):
        url = raw_qs[4:]
    if not url:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "missing url parameter"})
    if len(request.query_params.getlist("url")) > 1:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "duplicate url parameter"})
    tokens = {(extract_api_token(request) or "").strip()}
    tokens.update((v or "").strip()
                  for v in request.query_params.getlist("access_token"))
    url = _strip_analyze_image_access_token(url, tokens)

    _ANALYZE_IMAGE_ERROR_STATUS = {
        "invalid url": 400,
        "domain not allowed": 403,
        "image too large": 413,
        "download blocked": 502,
        "invalid image": 422,
        "download failed": 502,
    }
    try:
        data, suffix = _download_analyze_image(url)
    except _AnalyzeImageError as e:
        _status = _ANALYZE_IMAGE_ERROR_STATUS.get(e.code, 502)
        raise HTTPException(status_code=_status, detail={"code": _status, "message": e.code, "url": url})
    except Exception as e:
        log.warning(f"analyze-image: download failed error_type={type(e).__name__}")
        raise HTTPException(status_code=502, detail={"code": 502, "message": "download failed", "url": url})

    tmp_path = None
    try:
        tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
        tmp_path = tmp.name
        try:
            tmp.write(data)
        finally:
            tmp.close()
        try:
            desc = _understand_image_path(tmp_path)
        except Exception as e:
            log.warning(f"analyze-image: understanding failed: {type(e).__name__}: {e}")
            desc = ""
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    return {"url": url, "description": desc or "(无法分析图片内容)"}


def _chat_thumbnail_bytes(fpath: str) -> bytes:
    try:
        st = os.stat(fpath)
        key = (fpath, st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    if key is not None and _THUMB_CACHE_MAX > 0:
        with _THUMB_CACHE_LOCK:
            cached = _THUMB_CACHE.get(key)
            if cached is not None:
                _THUMB_CACHE.pop(key)
                _THUMB_CACHE[key] = cached
                return cached
    from PIL import Image as _PILImg
    import io as _io
    pil_img = _PILImg.open(fpath)
    if pil_img.mode != "RGB":
        pil_img = pil_img.convert("RGB")
    max_dim = 300
    w, h = pil_img.size
    if max(w, h) > max_dim:
        scale = max_dim / max(w, h)
        pil_img = pil_img.resize((int(w * scale), int(h * scale)),
                                 getattr(_PILImg, 'Resampling', _PILImg).LANCZOS)
    buf = _io.BytesIO()
    pil_img.save(buf, format="JPEG", quality=75, optimize=True)
    data = buf.getvalue()
    if key is not None and _THUMB_CACHE_MAX > 0:
        with _THUMB_CACHE_LOCK:
            _THUMB_CACHE.pop(key, None)
            _THUMB_CACHE[key] = data
            while len(_THUMB_CACHE) > _THUMB_CACHE_MAX:
                _THUMB_CACHE.pop(next(iter(_THUMB_CACHE)))
    return data


@router.get("/image/{conv_id}/{filename}",
            operation_id="chat_image_get",
            summary="Serve chat image",
            description="Serves a chat image belonging to a live conversation owned by the current user.",
            responses={
                200: {
                    "description": "Chat image binary",
                    "content": {
                        "image/png": {"schema": {"type": "string", "format": "binary"}},
                        "image/jpeg": {"schema": {"type": "string", "format": "binary"}},
                    },
                },
                400: {"description": "Invalid path"},
                404: {"description": "Image not found"},
            })
def serve_chat_image(conv_id: str, filename: str, thumb: str = Query(default=""),
                     user: dict = Depends(get_current_user_or_api_key)):
    import os as _os
    from fastapi.responses import FileResponse, Response
    _grape_root = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))))
    import re as _re
    if not _re.match(r'^[a-zA-Z0-9_\-]+$', conv_id) or not _re.match(r'^[a-zA-Z0-9_\-]+\.(png|jpg|jpeg)$', filename):
        raise HTTPException(status_code=400, detail="Invalid path")
    _require_live_conversation_cached(conv_id, user, "对话未找到")
    fpath = _os.path.join(_grape_root, "data", "chat_images", conv_id, filename)
    if not _os.path.isfile(fpath):
        raise HTTPException(status_code=404, detail="Image not found")

    _headers = {"Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff"}
    if thumb == "1":
        try:
            resp = Response(content=_chat_thumbnail_bytes(fpath),
                            media_type="image/jpeg", headers=_headers)
            resp.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
            return resp
        except Exception:
            pass

    _mt = "image/jpeg" if fpath.lower().endswith((".jpg", ".jpeg")) else "image/png"
    resp = FileResponse(fpath, media_type=_mt, headers=_headers)
    from src.domains.runtime.storage.upload_guard import apply_upload_security_headers
    return apply_upload_security_headers(resp, filename)

@router.get("/conversations", operation_id="chat_conversations", summary="List conversations", description="Lists conversations (optionally filtered by repo_key).")
def list_conversations(repo_key: str = Query(default=""), user: dict = Depends(require_no_session_token)):
    convs = get_user_conversations(user["id"], repo_key=repo_key)
    return {"conversations": convs}

class NewConversationBody(BaseModel):
    repo_key: str = ""

def _create_conversation_or_http_error(user_id, repo_key: str = "", **kwargs) -> str:
    """新建会话；库上索引形态不对时给出结构化可恢复错误而不是裸 500。

    Issue ：生产库残留全列唯一索引（迁移 010 未执行）时 general 会话必然撞键，
    裸 500 只留一条 traceback、前端也无法提示可重试。索引形态本身由启动/巡检健康检查
    主动告警（见 `src/domains/runtime/migrations/chat_conv_index_health.py`）。
    """
    try:
        return create_conversation(user_id, repo_key=repo_key, **kwargs)
    except ConversationDuplicateUnresolved as e:
        raise HTTPException(status_code=503, detail={
            "code": 503, "error": e.code, "message": "新建对话失败，请稍后重试",
            "retryable": bool(getattr(e, "retryable", True))})

@router.post("/conversations", operation_id="chat_conversations_create", summary="Create conversation", description="Creates a new chat conversation for a repo_key.")
@audited
def new_conversation(body: NewConversationBody, user: dict = Depends(require_no_session_token)):
    if body.repo_key:
        check_repo_access(user, body.repo_key)
    cid = _create_conversation_or_http_error(user["id"], repo_key=body.repo_key)
    return {"conversation_id": cid}

def _require_live_conversation(conv_id: str, user: dict, not_found: str = "对话不存在") -> dict:
    conv = get_conversation(conv_id)
    if not conv or str(conv["user_id"]) != str(user["id"]) or conv.get("deleted_at"):
        raise HTTPException(status_code=404, detail={"code": 404, "message": not_found})
    return conv


def _require_live_conversation_cached(conv_id: str, user: dict, not_found: str = "对话不存在") -> None:
    if _LIVE_CONV_CACHE_MAX <= 0 or _LIVE_CONV_CACHE_TTL_SEC <= 0:
        _require_live_conversation(conv_id, user, not_found)
        return
    key = (str(conv_id), str(user["id"]))
    now = time.monotonic()
    with _LIVE_CONV_CACHE_LOCK:
        expires_at = _LIVE_CONV_CACHE.get(key)
        if expires_at is not None and expires_at > now:
            return
    _require_live_conversation(conv_id, user, not_found)
    with _LIVE_CONV_CACHE_LOCK:
        if len(_LIVE_CONV_CACHE) >= _LIVE_CONV_CACHE_MAX:
            expired = [k for k, exp in _LIVE_CONV_CACHE.items() if exp <= now]
            for k in expired:
                _LIVE_CONV_CACHE.pop(k, None)
            while len(_LIVE_CONV_CACHE) >= _LIVE_CONV_CACHE_MAX:
                _LIVE_CONV_CACHE.pop(next(iter(_LIVE_CONV_CACHE)))
        _LIVE_CONV_CACHE[key] = now + _LIVE_CONV_CACHE_TTL_SEC


def _invalidate_live_conversation_cache(conv_id: str, user_id) -> None:
    with _LIVE_CONV_CACHE_LOCK:
        _LIVE_CONV_CACHE.pop((str(conv_id), str(user_id)), None)


@router.delete("/conversations/{conv_id}", operation_id="chat_conversations_delete", summary="Delete conversation", description="Soft-deletes a conversation (records operator/time); its messages and workspace are kept for recovery.")
@audited
def remove_conversation(conv_id: str, user: dict = Depends(require_no_session_token)):
    _require_live_conversation(conv_id, user, "对话未找到")
    try:
        _rt.clear_issue_conversation_ref_any(conv_id)
    except Exception as e:
        log.error(f"[Chat delete] clear issue.conversation_id failed: conv={conv_id} err={e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "删除失败，请重试"})
    if not soft_delete_conversation(conv_id, user["id"]):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "对话未找到"})
    _invalidate_live_conversation_cache(conv_id, user["id"])
    return {"message": "对话已删除"}

class EnsureIssueConvBody(BaseModel):
    repo_key: str
    issue_number: int

@router.post("/conversations/ensure-issue", operation_id="chat_conversations_ensure_issue", summary="Ensure issue conversation", description="Finds or creates an Issue-scoped conversation by repo_key + issue_number (used by task-center jump). A conversation the user deleted is not silently rebuilt: the response carries deleted=true so the client can prompt.")
@audited
def ensure_issue_conversation(body: EnsureIssueConvBody, user: dict = Depends(require_no_session_token)):
    from src.domains.runtime.issues_center import _ensure_task_conversation, _get_issue_title
    from src.kernel.repo_key import to_repo_key
    check_repo_access(user, body.repo_key)
    rk = to_repo_key(body.repo_key)
    if (get_conversation_by_repo_issue_type(user["id"], rk, body.issue_number, conv_type="task") is None
            and has_deleted_task_conversation(user["id"], rk, body.issue_number)):
        return {"conversation_id": "", "deleted": True}
    title = ""
    try:
        title = _get_issue_title(rk, body.issue_number)
    except Exception:
        pass
    conv_id = _ensure_task_conversation(user["id"], rk, body.issue_number, title=title)
    if not conv_id:
        raise HTTPException(status_code=500, detail={"code": 500, "message": "创建会话失败"})
    try:
        from src.kernel.session_manager import db as _db, db_lock as _dl
        with _dl:
            c = _db.cursor()
            c.execute("UPDATE issue SET conversation_id=? WHERE repo_key=? AND issue_number=?",
                      (conv_id, rk, body.issue_number))
            _db.commit()
    except Exception:
        pass
    try:
        from src.domains.runtime.pipeline.event_pipeline import _sync_issue_comments_to_conversation
        from src.kernel.repo_key import from_repo_key
        from src.kernel.repo import Repo
        _repo = from_repo_key(rk)
        _token = Repo(rk).bot_token
        if _repo and _token:
            _sync_issue_comments_to_conversation(rk, body.issue_number, _token, repository=_repo)
    except Exception:
        pass
    return {"conversation_id": conv_id}

@router.get("/messages/{conv_id}", operation_id="chat_messages", summary="List conversation messages", description="Lists messages of a conversation (limit/before pagination).")
def list_messages(conv_id: str, before: int = Query(0, ge=0), user: dict = Depends(require_no_session_token)):
    conv = _require_live_conversation(conv_id, user, "对话未找到")
    if not before and conv.get("conv_type") == "task" and conv.get("issue_number"):
        try:
            from src.domains.runtime.pipeline.event_pipeline import _sync_issue_comments_to_conversation
            from src.kernel.repo_key import from_repo_key
            from src.kernel.repo import Repo
            _rk = conv.get("repo_key", "")
            _repo = from_repo_key(_rk) if _rk else ""
            _token = Repo(_rk).bot_token if _rk else ""
            if _repo and _token:
                _sync_issue_comments_to_conversation(_rk, conv["issue_number"], _token, repository=_repo)
        except Exception:
            pass
    msgs = get_messages(conv_id, before_id=before)
    return {"messages": msgs, "conversation": conv}

_CHAT_ENQUEUE_MAP: dict[str, str] = {}

_AGENT_ROLES = ("agent", "assistant")


def _status_from_generate_status(gen_status) -> tuple[str, str]:
    try:
        status = int(gen_status or 0)
    except (TypeError, ValueError):
        status = 0
    if status == GEN_STATUS_DONE:
        return ("done", "")
    if status == GEN_STATUS_STOPPED:
        return ("cancelled", "")
    return ("error", "生成失败")


def _enqueue_tid_for(task_id: str) -> str:
    enqueue_tid = _CHAT_ENQUEUE_MAP.get(task_id, "")
    if not enqueue_tid and task_id and not str(task_id).startswith("chat_"):
        enqueue_tid = task_id
    return enqueue_tid


def _terminate_chat_task(task_id: str, reason: str = "", cancel_local: bool = True,
                         cause: str = "stop") -> bool:
    from src.api.chat_task_manager import ChatTaskManager

    terminated = False
    if cancel_local:
        terminated = ChatTaskManager.cancel(task_id, reason=reason, cause=cause)
    enqueue_tid = _enqueue_tid_for(task_id)
    if enqueue_tid:
        try:
            from src.domains.runtime.engine.service import cancel_task as _svc_cancel_task
            _svc_cancel_task(enqueue_tid)
            terminated = True
        except Exception as e:
            log.warning(f"[Chat terminate] cancel remote task failed: task={task_id} "
                        f"enqueue_tid={enqueue_tid} err={e}")
    return terminated


def _is_task_stopped(task_id: str) -> bool:
    if is_task_stopped(task_id):
        return True
    from src.api.chat_task_manager import ChatTaskManager
    st = ChatTaskManager.get_status(task_id)
    return bool(st and st.get("status") == "cancelled")

@router.post("/tasks/{task_id}/cancel", operation_id="chat_task_cancel", summary="Cancel a running chat task", description="Stops the current reply generation without deleting messages (reuses #136 termination). Owner-only, idempotent for terminal tasks.")
@audited
def cancel_chat_task(task_id: str, request: Request,
                      user: dict = Depends(require_no_session_token)):
    from src.api.chat_task_manager import ChatTaskManager

    rows = [tuple(r) for r in _rt.read_all_any("messages_by_task", (task_id,))]
    user_rows = [r for r in rows if r[1] == "user"]
    if not user_rows:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "任务不存在"})
    conv_id = user_rows[-1][4] or ""
    conv = get_conversation(conv_id)
    if not conv or str(conv["user_id"]) != str(user["id"]):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "任务不存在"})

    agent_rows = [r for r in rows if r[1] in _AGENT_ROLES]
    mem = ChatTaskManager.get_status(task_id)
    if (mem and mem["status"] in ("done", "error")) or \
            any(int(r[2] or 0) in (GEN_STATUS_DONE, GEN_STATUS_FAILED) for r in agent_rows):
        return {"cancelled": False, "task_id": task_id, "terminated": False}
    if (mem and mem["status"] == "cancelled") or int(user_rows[-1][2] or 0) == GEN_STATUS_STOPPED or \
            any(int(r[2] or 0) == GEN_STATUS_STOPPED for r in agent_rows):
        return {"cancelled": True, "task_id": task_id, "terminated": False}

    converted = mark_task_stopped(task_id) > 0
    if not converted:
        agent_rows = [r for r in rows if r[1] in _AGENT_ROLES]
        mem = ChatTaskManager.get_status(task_id)
        already_stopped = (mem and mem["status"] == "cancelled") or \
            int(user_rows[-1][2] or 0) == GEN_STATUS_STOPPED or \
            any(int(r[2] or 0) == GEN_STATUS_STOPPED for r in agent_rows)
        if already_stopped:
            return {"cancelled": True, "task_id": task_id, "terminated": False}
        return {"cancelled": False, "task_id": task_id, "terminated": False}
    enqueue_tid = _enqueue_tid_for(task_id)
    terminated = _terminate_chat_task(task_id, reason="用户停止生成",
                                      cancel_local=not bool(enqueue_tid))
    log.info(f"[Chat cancel] task={task_id} conv={conv_id} terminated={terminated} "
             f"user={user['username']}")
    try:
        mgmt_public.log_audit(
            "chat_task_cancelled", user_id=user.get("id") or 0,
            operator_id=user.get("id") or 0,
            ip=(request.client.host if request and request.client else "") or "",
            detail={"task_id": str(task_id), "conv_id": str(conv_id),
                    "terminated": bool(terminated)})
    except Exception as _audit_err:
        log.warning(f"[Chat cancel] audit log failed: {_audit_err}")
    return {"cancelled": True, "task_id": task_id, "terminated": terminated}

@router.post("/messages/{msg_id}/recall", operation_id="chat_recall_message", summary="Recall a message", description="Soft-deletes own user message and terminates the agent execution it triggered (reuses #136 stop mechanism). The original text is kept for re-editing.")
@audited
async def recall_chat_message(msg_id: int, user: dict = Depends(require_no_session_token)):
    msg = get_message(msg_id)
    if not msg:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "消息不存在"})
    conv = get_conversation(msg["conversation_id"])
    if not conv or str(conv["user_id"]) != str(user["id"]):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "消息不存在"})
    if msg["role"] != "user":
        raise HTTPException(status_code=400, detail={"code": 400, "message": "仅支持撤回自己发送的消息"})
    if msg.get("deleted"):
        task_id = msg.get("task_id") or ""
        return {"recalled": True, "message_id": msg_id, "task_id": task_id, "terminated": False}

    task_id = msg.get("task_id") or ""
    recall_message(msg_id)
    recall_agent_replies_by_task(task_id)
    terminated = _terminate_chat_task(task_id, reason="用户撤回消息，终止执行", cause="recall")
    if task_id and not _enqueue_tid_for(task_id):
        log.info(f"[Chat recall] cross-master recall: local map miss task_id={task_id}; "
                 f"the owning master's loop will cancel the enqueued task")
    log.info(f"[Chat recall] msg={msg_id} conv={msg['conversation_id']} task={task_id} "
             f"terminated={terminated} user={user['username']}")
    return {"recalled": True, "message_id": msg_id, "task_id": task_id, "terminated": terminated}

def _auto_title(conv: dict, message: str):
    if conv and not conv.get("title") and message:
        title = message.strip()[:30]
        if len(message) > 30:
            title += "..."
        update_conversation(conv["id"], title=title)

def _dispatch_push_to_main_loop(coro):
    import asyncio
    loop = _CHAT_MAIN_LOOP
    if loop is not None and loop.is_running():
        try:
            fut = asyncio.run_coroutine_threadsafe(coro, loop)
            fut.add_done_callback(lambda f: f.exception() if not f.cancelled() and f.exception() else None)
            return fut
        except Exception as e:
            log.warning(f"Chat web->feishu push dispatch failed: {e}")
    try:
        asyncio.run(coro)
    except Exception as e:
        log.warning(f"Chat web->feishu push (fallback) failed: {e}")
    return None

async def _push_reply_to_feishu(conv: dict | None, user: dict, text: str):
    try:
        im_channel_id = (conv or {}).get("im_channel_id", "")
        if not im_channel_id:
            return
        from src.domains.runtime.issues_center import _get_feishu_open_id
        _repo_key = (conv or {}).get("repo_key", "")
        open_id = _get_feishu_open_id(user.get("username", ""), _repo_key)
        if not open_id and im_channel_id.startswith("ou_"):
            open_id = im_channel_id
        if not open_id:
            return
        from src.domains.runtime.im.engine_wiring import get_active_installation
        inst = get_active_installation("user", owner_user_id=str(user.get("id") or ""),
                                       channel_type="feishu")
        if not inst:
            return
        cfg = inst.get("config") or {}
        app_id, app_secret = str(cfg.get("app_id", "")), str(cfg.get("app_secret", ""))
        if not app_id or not app_secret:
            return
        from src.domains.runtime.im.engine_wiring import feishu_api
        from src.domains.runtime.im.feishu_async import BotContext
        api = feishu_api(app_id)
        ctx = _feishu_push_ctx(app_id, app_secret)
        await api.send_card_to_user(ctx, open_id, f"[来自Web] {text[:1800]}", title="Chat Agent")
        log.info(f"Chat web->feishu push: conv={(conv or {}).get('id')} "
                 f"open_id={open_id[:20]} text_len={len(text)}")
    except Exception as e:
        log.warning(f"Chat web->feishu push failed: {e}")

def _resolve_gitcode_token(user_token: str, repo_key: str = "") -> str:
    if user_token:
        return user_token
    if repo_key:
        try:
            from src.kernel.token_service import resolve_repo_token
            _result = resolve_repo_token(repo_key)
            if _result.token:
                return _result.token
            from src.kernel.token_service import detect_and_mark_repo_token_expired
            _error_code = detect_and_mark_repo_token_expired(repo_key)
            if _error_code:
                log.warning(f"Chat resolve token: token expired (error_code={_error_code}), repo={repo_key}")
        except Exception as e:
            log.warning(f"Chat resolve token failed: {e}")
    return ""

def _build_web_user_info(user: dict, acc: dict | None = None) -> str:
    try:
        username = (user.get("username") or "").strip()
        if not username:
            return ""
        lines = ["## 用户基本信息"]
        lines.append(f"  Grape 账号：{username}")
        try:
            from src.domains.mgmt.public import list_platform_links
            from src.domains.runtime.vcs.platform_card import (
                list_vcs_platforms as _lvp, display_name_for_repo_key as _dname)
            _idents = [i for i in (list_platform_links(str(user.get("id") or "")) or [])
                       if (i.get("external_login") or "").strip()]
            _order = {p: n for n, p in enumerate(_lvp())}
            _idents.sort(key=lambda i: _order.get(i.get("provider") or "", len(_order)))
            for _i in _idents:
                _p = _i.get("provider") or ""
                lines.append(f"  {_dname(f'{_p}:x/x')} 登录名：{_i['external_login']}")
        except Exception as _e:
            log.warning(f"_build_web_user_info: platform identities unavailable: {_e}")
        nickname = (acc or {}).get("nickname") or ""
        if nickname and nickname != username:
            lines.append(f"  昵称：{nickname}")
        return "\n".join(lines)
    except Exception:
        return ""

def _build_chat_prompt_for(cfg: dict, user: dict, acc: dict | None, history: list,
                           repo_key: str, conv: dict | None, message: str,
                           skill_name: str = "", skill_id: int = 0, *,
                           backend_name: str = "", runtime_id=None,
                           has_valid_session=None, plugins=None):
    if has_valid_session is None:
        runtime_session_id = conv.get("runtime_session_id", "") if conv else ""
        runtime_session_id, has_valid_session = _engine_aware_session_gate(cfg, runtime_session_id)
    else:
        runtime_session_id = None
    if runtime_id is None:
        runtime_id = cfg.get("runtime_id", 0)
    account = user.get("username") or ""
    if conv and conv.get("conv_type") == "task":
        from src.kernel.prompt_builder import build_issue_chat_prompt
        prompt = build_issue_chat_prompt(message, repo_key, history, conv,
                                         account=account, runtime_id=runtime_id,
                                         has_valid_session=has_valid_session,
                                         plugins=plugins,
                                         user_id=str(user.get("id") or ""))
    else:
        prompt = build_general_chat_prompt(message, repo_key, history, skill_name, skill_id,
                                           runtime_id=runtime_id,
                                           backend_name=backend_name,
                                           user_info=_build_web_user_info(user, acc),
                                           has_valid_session=has_valid_session,
                                           plugins=plugins,
                                           user_id=str(user.get("id") or ""))
    return prompt, runtime_session_id

def _save_chat_images(image_data: str, conv_id: str) -> list:
    if not image_data:
        return []
    try:
        import base64 as _b64, os as _os, time as _time
        s = image_data.strip()
        if s.startswith("["):
            images = json.loads(s)
        else:
            images = [s]
        _grape_root = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))))
        img_dir = _os.path.join(_grape_root, "data", "chat_images", conv_id)
        _os.makedirs(img_dir, exist_ok=True)
        urls = []
        for i, b64 in enumerate(images):
            if not b64:
                continue
            text = b64.strip()
            raw = text
            _ct = ""
            if text.startswith("data:"):
                meta, sep, body = text[5:].partition(",")
                if sep:
                    raw = body
                    _ct = meta.split(";", 1)[0]
            try:
                img_bytes = _b64.b64decode(raw)
            except Exception:
                continue
            from src.domains.runtime.storage.upload_guard import (
                BITMAP_EXTS, bitmap_ext_from_magic, validate_upload)
            _img_ext = bitmap_ext_from_magic(img_bytes)
            if not _img_ext:
                log.warning("Chat: image upload rejected (not a bitmap image)")
                continue
            try:
                validate_upload("image" + _img_ext, _ct, img_bytes, BITMAP_EXTS)
            except Exception as _ve:
                log.warning(f"Chat: image upload rejected: {_ve}")
                continue
            try:
                from PIL import Image as _PILImg
                import io as _io
                pil_img = _PILImg.open(_io.BytesIO(img_bytes))
                if pil_img.mode in ("RGBA", "LA", "P"):
                    pil_img = pil_img.convert("RGB")
                elif pil_img.mode != "RGB":
                    pil_img = pil_img.convert("RGB")
                max_dim = 800
                w, h = pil_img.size
                if max(w, h) > max_dim:
                    scale = max_dim / max(w, h)
                    pil_img = pil_img.resize((int(w * scale), int(h * scale)), getattr(_PILImg, 'Resampling', _PILImg).LANCZOS)
                buf = _io.BytesIO()
                pil_img.save(buf, format="JPEG", quality=85, optimize=True)
                img_bytes = buf.getvalue()
            except Exception as e:
                log.warning(f"Chat: image compress failed, using raw: {e}")
            ts = int(_time.time() * 1000)
            fname = f"{ts}_{i}.jpg"
            fpath = _os.path.join(img_dir, fname)
            with open(fpath, "wb") as f:
                f.write(img_bytes)
            urls.append(f"/api/chat/image/{conv_id}/{fname}")
            log.info(f"Chat: saved image {fpath} ({len(img_bytes)} bytes)")
        return urls
    except Exception as e:
        log.warning(f"Chat: save images failed: {e}")
        return []

def _build_image_markers(urls: list) -> str:
    if not urls:
        return ""
    return "\n" + "\n".join(f"[chat_img:{u}]" for u in urls)

def _understand_image(image_data: str) -> str:
    if not image_data:
        return ""

    try:
        import importlib.util as _ilu
        import os as _os
        _spec = _ilu.spec_from_file_location("image_understanding",
            _os.path.join(_os.path.dirname(__file__), "..", "agents", "image_understanding.py"))
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)

        images = []
        s = image_data.strip()
        if s.startswith("["):
            images = json.loads(s)
        else:
            images = [s]

        parts = []
        for i, b64 in enumerate(images):
            if not b64:
                continue
            desc = _mod.understand_image_from_base64(b64)
            if desc:
                if len(images) > 1:
                    parts.append(f"### 图片 {i+1}\n{desc}")
                else:
                    parts.append(desc)
            else:
                if len(images) > 1:
                    parts.append(f"### 图片 {i+1}\n用户上传了一张图片，但未能提取有效信息。")
                else:
                    parts.append("用户上传了一张图片，但未能提取有效信息。")

        if not parts:
            return ""
        result = "\n\n".join(parts)
        if len(images) > 1:
            result = f"## 用户上传了 {len(images)} 张图片\n\n{result}\n\n## 请基于以上图片信息回答用户问题"
        else:
            result = result + "\n\n## 请基于以上图片信息回答用户问题"
        from src.kernel.prompt_untrusted import sanitize_untrusted_media_analysis
        result = sanitize_untrusted_media_analysis(result)
        log.info(f"Web Chat: {len(images)} image(s) understood, {len(result)} chars total")
        return result
    except Exception as e:
        log.warning(f"Web Chat: image understanding failed: {e}")
        return f"用户上传了图片，但分析出错: {e}"

def _understand_video(video_data: str) -> str:
    if not video_data:
        return ""
    try:
        import importlib.util as _ilu
        import os as _os
        _spec = _ilu.spec_from_file_location("image_understanding",
            _os.path.join(_os.path.dirname(__file__), "..", "agents", "image_understanding.py"))
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)

        raw = video_data
        if raw.startswith("data:"):
            raw = raw.split(",", 1)[-1]
        import base64 as _b64
        desc = _mod.understand_video_from_bytes(_b64.b64decode(raw))
        if desc:
            from src.kernel.prompt_untrusted import sanitize_untrusted_media_analysis
            desc = sanitize_untrusted_media_analysis(desc)
            log.info(f"Web Chat: video understood, {len(desc)} chars")
            return desc
        return "用户上传了一个视频，但未能提取有效信息。"
    except Exception as e:
        log.warning(f"Web Chat: video understanding failed: {e}")
        return f"用户上传了视频，但分析出错: {e}"


from src.domains.runtime.routes import chat_files as _chat_files_mod
from src.domains.runtime.routes.chat_files import (
    CHAT_FILE_MAX_BYTES, CHAT_FILE_MAX_COUNT,
    _build_file_markers, _parse_chat_file_items, _save_chat_files,
    _understand_files, serve_chat_file, chat_file_key, get_chat_file_storage,
)
router.include_router(_chat_files_mod.router)

from src.api.chat_session_env import chat_session_env_extra, chat_repo_env

@router.post("/send", operation_id="chat_send", summary="Send message", description="Sends a chat message and returns the full assistant reply (text/structured).")
@audited
async def send_message(body: ChatMessage, user: dict = Depends(require_no_session_token)):
    conv_id = body.conversation_id
    if conv_id:
        conv = _require_live_conversation(conv_id, user)
    else:
        conv_id = _create_conversation_or_http_error(user["id"], body.repo_key)
        conv = get_conversation(conv_id)

    _dev_action = ""
    _task_issue_num = 0
    _task_repo_key = ""
    if conv and conv.get("conv_type") == "task" and conv.get("issue_number"):
        _task_issue_num = conv["issue_number"]
        _task_repo_key = conv.get("repo_key", "")
        import logging as _log_mod
        _chat_log = _log_mod.getLogger("devops-bot")
        from src.domains.runtime.developer_commands import command_action, parse_developer_command
        _dev_action = command_action(parse_developer_command(body.message))

    cfg = _get_chat_config(user["id"])
    backend_name = cfg.get("backend", "")
    skill_name = cfg.get("skill", "") or "chat"
    skill_id = cfg.get("skill_id", 0) or 0
    acc = _get_acc(user["username"]) or {}
    history = get_messages(conv_id, limit=20) if body.conversation_id else []
    repo_key = conv.get("repo_key", "") if conv else body.repo_key

    def _user_turn_content() -> str:
        return (body.message
                + _build_image_markers(_save_chat_images(body.image_data, conv_id))
                + _build_file_markers(_save_chat_files(body.file_data, conv_id)))

    if _dev_action:
        import logging as _log_mod
        _chat_log = _log_mod.getLogger("devops-bot")
        _cmd_reply = ""
        _cmd_key = ""
        if _dev_action == "confirm_done":
            try:
                from src.domains.runtime.issues_center import CONFIRMABLE_ISSUE_STATUSES, confirm_issue_done
                _affected = confirm_issue_done(_task_repo_key, _task_issue_num, confirmed_by="chat_agent",
                                               extra_statuses=CONFIRMABLE_ISSUE_STATUSES,
                                               skip_stage_if_no_change=True)
                if not _affected:
                    _msg = "当前任务状态无法确认完成"
                    add_message(conv_id, "assistant", _msg)
                    return {"conversation_id": conv_id, "reply": _msg, "task_command": "done_failed"}
                add_message(conv_id, "assistant", "✅ 任务已确认完成")
                return {"conversation_id": conv_id, "reply": "✅ 任务已确认完成", "task_command": "done"}
            except Exception as _e:
                _chat_log.warning(f"Chat command confirm_done failed: {_e}")
        elif _dev_action == "cancel_task":
            try:
                from src.domains.runtime.issues_center import cancel_issue_task
                cancel_issue_task(_task_repo_key, _task_issue_num)
                _cmd_reply, _cmd_key = "任务已取消", "cancel"
            except Exception as _e:
                _chat_log.warning(f"Chat command cancel failed: {_e}")
        elif _dev_action == "resume_task":
            try:
                from src.domains.runtime.issues_center import resume_issue_task
                resume_issue_task(_task_repo_key, _task_issue_num)
                _cmd_reply, _cmd_key = "任务已恢复", "resume"
            except Exception as _e:
                _chat_log.warning(f"Chat command resume failed: {_e}")
        if _cmd_reply:
            add_message(conv_id, "user", _user_turn_content())
            add_message(conv_id, "assistant", _cmd_reply)
            return {"conversation_id": conv_id, "reply": _cmd_reply, "task_command": _cmd_key}

    _dispatch = _resolve_chat_dispatch_target(cfg, user, repo_key,
                                              conversation_issue_id(conv))
    if _dispatch.rejected:
        _warn = _dispatch.error
        add_message(conv_id, "agent", _warn)
        await _push_reply_to_feishu(conv, user, _warn)
        return _dispatch_rejection_receipt(_dispatch, conv_id, reply=True)

    add_message(conv_id, "user", _user_turn_content())

    mark_task_processing_by_conversation(conv_id)

    from src.api.deps import get_user_token_for_repo
    user_token = get_user_token_for_repo(repo_key, user["username"], user_id=user["id"])
    gitcode_token = _resolve_gitcode_token(user_token, repo_key)
    _plugins = _resolve_effective_plugins(body.plugins, cfg)
    _validate_plugins(_plugins, repo_key)
    prompt, runtime_session_id = _build_chat_prompt_for(cfg, user, acc, history, repo_key, conv, body.message,
                                                        skill_name, skill_id, backend_name=backend_name,
                                                        plugins=_plugins)

    from src.kernel.config import log
    log.info(f"Chat send: backend={backend_name or '(none)'}, skill={skill_name}, has_token={bool(gitcode_token)}, user_msg={body.message[:100]}")

    if not gitcode_token and repo_key:
        _is_task_conv = conv and conv.get("conv_type") == "task"
        if _is_task_conv:
            _warn = "⚠️ Token 已过期或未配置，请在设置页重新绑定 Token 后重试"
            add_message(conv_id, "agent", _warn)
            return {"reply": _warn, "conversation_id": conv_id, "error_code": "TOKEN_EXPIRED"}
        else:
            log.warning(f"Chat send: no token for repo={repo_key}, but non-task conv — agent will start without VCS token")

    if body.image_data:
        prompt += "\n\n" + _understand_image(body.image_data)

    if body.file_data:
        prompt += "\n\n" + _understand_files(body.file_data)

    if body.video_data:
        prompt += "\n\n" + _understand_video(body.video_data)

    from src.domains.runtime.engine.service import EXEC_MODE_DIRECT, runtime_credential_id
    _rid = int(_dispatch.runtime_id or 0)
    _cid = runtime_credential_id(_rid)
    kind = _dispatch.kind or ""
    if _chat_local_direct_blocked(_rid, _cid):
        _raise_local_direct_disabled()
    if kind != EXEC_MODE_DIRECT:
        _result = _enqueue_chat(user, conv_id, body.message, repo_key, skill_name, skill_id, gitcode_token, body.image_data, body.video_data, _plugins, body.file_data)
        if _result.get("status") == "error" or _result.get("error_code"):
            _warn = _result.get("reply") or _result.get("error") or CHAT_ENGINE_UNAVAILABLE_REPLY
            add_message(conv_id, "agent", _warn)
            await _push_reply_to_feishu(conv, user, _warn)
            _result["reply"] = _warn
        return _result

    from src.domains.runtime.engine.executor import stream_chat_agent
    loop = asyncio.get_event_loop()
    collected = []
    new_runtime_session_id = ""
    _send_error = ""

    def run_agent():
        nonlocal new_runtime_session_id, _send_error
        from src.domains.insight.public import master_run, new_run_id
        _mu = master_run("chat", new_run_id("chat"), engine=backend_name,
                        cwd=_get_chat_cwd(user["id"], repo_key, conv_id),
                        session_id=runtime_session_id,
                        attr={"repo_key": repo_key, "scene_id": conv_id,
                              "agent_type": "chat", "user_id": user["id"],
                              "engine_id": _rid})
        _mu.start()
        try:
            with _CHAT_AGENT_SEMAPHORE:
                for evt_type, data in stream_chat_agent(
                    prompt=prompt, cwd=_get_chat_cwd(user["id"], repo_key, conv_id), session_id=runtime_session_id,
                    backend_name=backend_name, user_id=user["id"],
                    account=user["username"], user_token=gitcode_token, agent_name="Chat Agent",
                    agent_label=f"[Agent:chat|user:{user['username']}]",
                    repo_key=repo_key,
                    env_extra=chat_session_env_extra(
                        user["id"], conv_id, repo_key, runtime_id=_rid,
                        issue_number=(conv or {}).get("issue_number") or ""),
                ):
                    _mu.feed(evt_type, data)
                    if evt_type == "step_start":
                        log.info(f"  ▶ {data}")
                    elif evt_type == "text":
                        log.info(f"  💬 {data[:120]}")
                    elif evt_type == "reasoning":
                        log.info(f"  🤔 {data[:120]}")
                    elif evt_type == "tool_use":
                        log.info(f"  🔧 {str(data)[:150]}")
                    elif evt_type == "step_finish":
                        log.info(f"  ✅ {data}")
                    elif evt_type == "done":
                        log.info(f"  ✅ Done: exit={data.get('exit_code')}, text_len={len(data.get('text',''))}")
                        if isinstance(data, dict):
                            _done_errs = data.get("errors") or []
                            _done_stderr = data.get("stderr") or ""
                            if _done_errs:
                                _send_error = " ".join(str(e) for e in _done_errs) + " " + str(_done_stderr)
                            elif _done_stderr:
                                _send_error = str(_done_stderr)

                    if evt_type == "text":
                        text = data.get("text", "") if isinstance(data, dict) else str(data)
                        if text:
                            collected.append(text)
                    elif evt_type == "done":
                        if isinstance(data, dict):
                            nsid = data.get("oc_session_id", "")
                            if nsid:
                                new_runtime_session_id = nsid
                            if not collected:
                                done_text = data.get("text", "")
                                if done_text:
                                    collected.append(done_text)
                    elif evt_type in ("error"):
                        _send_error = str(data)[:500]
                        break
        finally:
            _mu.finish(session_id=new_runtime_session_id)
        return "".join(collected)

    reply = await loop.run_in_executor(None, run_agent)
    if not reply:
        reply = f"收到您的消息：「{body.message}」\n\n当前使用 {backend_name} 后端处理。"

    _error_code = ""
    if repo_key and _send_error:
        _err_lower = _send_error.lower()
        _is_401 = is_auth_401_error(_err_lower)
        if _is_401:
            try:
                from src.kernel.token_service import detect_and_mark_repo_token_expired
                _error_code = detect_and_mark_repo_token_expired(repo_key) or ""
            except Exception as _e:
                log.warning(f"Chat post-exec 401 detect failed: {_e}")
            if _error_code:
                from src.domains.runtime.vcs.platform_card import display_name_for_repo_key
                _pName = display_name_for_repo_key(repo_key)
                reply = f"⚠️ {_pName} Token 已过期或被撤销，请在设置页重新绑定 Token 后重试。"

    _add_agent_message(conv_id, reply, plugins=_plugins)
    touch_conversation(conv_id)
    await _push_reply_to_feishu(conv, user, reply)
    if new_runtime_session_id:
        update_conversation(conv_id, runtime_session_id=new_runtime_session_id)
    _result = {"reply": reply, "conversation_id": conv_id}
    if _error_code:
        _result["error_code"] = _error_code
    return _result

@router.post("/send/stream", operation_id="chat_send_stream", summary="Send message (SSE stream)", description="Sends a chat message over SSE: data:{delta} ... then data:{done}.")
@audited
async def send_message_stream(body: ChatMessage, user: dict = Depends(require_no_session_token)):
    conv_id = body.conversation_id
    if conv_id:
        conv = _require_live_conversation(conv_id, user)
    else:
        conv_id = _create_conversation_or_http_error(user["id"], body.repo_key)
    conv = get_conversation(conv_id)
    _auto_title(conv, body.message)

    import uuid as _uuid
    chat_task_id = "chat_" + _uuid.uuid4().hex[:12]

    cfg = _get_chat_config(user["id"])
    backend_name = cfg.get("backend", "")
    skill_name = cfg.get("skill", "") or "chat"
    skill_id = cfg.get("skill_id", 0) or 0
    repo_key = conv.get("repo_key", "") if conv else body.repo_key
    _plugins = _resolve_effective_plugins(body.plugins, cfg)
    _validate_plugins(_plugins, repo_key)

    _dispatch = _resolve_chat_dispatch_target(cfg, user, repo_key,
                                              conversation_issue_id(conv))
    if _dispatch.rejected:
        _reply = _dispatch.error
        add_message(conv_id, "agent", _reply, plugins=_plugins)
        await _push_reply_to_feishu(conv, user, _reply)
        return _sse_response(_dispatch_rejection_event(_dispatch, conv_id))

    add_message(conv_id, "user", body.message + _build_image_markers(_save_chat_images(body.image_data, conv_id)) + _build_file_markers(_save_chat_files(body.file_data, conv_id)), task_id=chat_task_id, generate_status=1)
    mark_task_processing_by_conversation(conv_id)

    acc = _get_acc(user["username"]) or {}
    history = get_messages(conv_id, limit=20)
    from src.api.deps import get_user_token_for_repo
    user_token = get_user_token_for_repo(repo_key, user["username"], user_id=user["id"])
    gitcode_token = _resolve_gitcode_token(user_token, repo_key)
    prompt, runtime_session_id = _build_chat_prompt_for(cfg, user, acc, history, repo_key, conv, body.message,
                                                        skill_name, skill_id, backend_name=backend_name,
                                                        plugins=_plugins)

    from src.kernel.config import log
    log.info(f"Chat send/stream: backend={backend_name or '(none)'}, skill={skill_name}, has_token={bool(gitcode_token)}, user_msg={body.message[:100]}")

    if body.image_data:
        prompt += "\n\n" + _understand_image(body.image_data)

    if body.file_data:
        prompt += "\n\n" + _understand_files(body.file_data)

    if body.video_data:
        prompt += "\n\n" + _understand_video(body.video_data)

    from src.domains.runtime.engine.service import EXEC_MODE_DIRECT, runtime_credential_id
    rid = int(_dispatch.runtime_id or 0)
    cid = runtime_credential_id(rid)
    kind = _dispatch.kind or ""
    if _chat_local_direct_blocked(rid, cid):
        _raise_local_direct_disabled()
    if kind != EXEC_MODE_DIRECT:
        import json as _json
        from src.domains.runtime.engine.service import enqueue_task, wait_task_terminal
        from src.domains.runtime.engine.engine_select import single_engine_pool_fields
        from src.api.session_store import get_or_create_agent_session

        session = get_or_create_agent_session(f"chat:{user['id']}", "chat", backend_name, runtime_id=rid)
        runtime_id = rid

        async def event_stream():
            yield f"data: {json.dumps({'type': '思考中', 'text': '', 'conversation_id': conv_id})}\n\n"
            final_text = ""
            new_sid = runtime_session_id
            if runtime_id:
                try:
                    tid = enqueue_task(
                        agent_session_id=session.get("id") or "",
                        runtime_id=runtime_id,
                        event_seq=None, issue_id=conversation_issue_id(conv),
                        repo_key=repo_key or f"chat:{user['id']}", agent_type="chat",
                        skill=skill_name or "chat",
                        skill_id=skill_id,
                        prompt=prompt, cwd=_get_chat_cwd(user["id"], repo_key, conv_id),
                        runtime_session_id=runtime_session_id,
                        event_type="chat",
                        account=user.get("username") or "", user_id=user["id"],
                        user_gitcode_token="",
                        **single_engine_pool_fields(runtime_id),
                        env_extra={**chat_session_env_extra(
                                      user["id"], conv_id, repo_key, runtime_id=runtime_id,
                                      issue_number=(conv or {}).get("issue_number") or ""),
                                   **resolve_task_server_env(runtime_id)},
                    )
                except Exception as e:
                    _err = _enqueue_failure_text(e)
                    _record_enqueue_failure(conv_id, _err, task_id=chat_task_id,
                                            plugins=_plugins,
                                            log_ctx="Chat stream enqueue failed")
                    yield f"data: {json.dumps(_sse_error_event(_err, 'CHAT_ENQUEUE_FAILED', conv_id))}\n\n"
                    return
                if not tid:
                    _err = _enqueue_failure_text()
                    _record_enqueue_failure(conv_id, _err, task_id=chat_task_id,
                                            plugins=_plugins,
                                            log_ctx="Chat stream enqueue returned empty tid")
                    yield f"data: {json.dumps(_sse_error_event(_err, 'CHAT_ENQUEUE_EMPTY', conv_id))}\n\n"
                    return
                log.info(f"Chat stream enqueued: task={tid} user={user['id']} conv={conv_id}")
                task = await wait_task_terminal(tid)
                final_text = task.get("result_text") or ""
                try:
                    usage = _json.loads(task.get("usage_json") or "{}") or {}
                    new_sid = usage.get("session_id") or runtime_session_id
                except Exception:
                    new_sid = runtime_session_id
                if final_text:
                    _display, _ = _normalize_chat_result(final_text)
                    yield f"data: {json.dumps({'type': '生成中', 'text': _display or final_text, 'conversation_id': conv_id})}\n\n"
            else:
                log.warning(f"Chat stream: no runtime for backend={backend_name}, fallback reply")

            if not final_text:
                final_text = f"收到您的消息：「{body.message}」\n\n当前使用 {backend_name} 后端处理。"
            _add_agent_message(conv_id, final_text, task_id=chat_task_id, generate_status=2, plugins=_plugins)
            touch_conversation(conv_id)
            await _push_reply_to_feishu(conv, user, final_text)
            if new_sid and new_sid != runtime_session_id:
                update_conversation(conv_id, runtime_session_id=new_sid)
            yield f"data: {json.dumps({'type': 'done', **_chat_done_payload(final_text, conversation_id=conv_id)})}\n\n"

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
        )

    from src.domains.runtime.engine.executor import stream_chat_agent

    async def event_stream():
        q = asyncio.Queue()
        loop = asyncio.get_running_loop()
        captured_session = ""

        def agent_worker():
            nonlocal captured_session
            _worker_final_text = ""
            _stream_error_detail = ""
            log.info(f"[Agent:chat|user:{user['username']}|repo:{repo_key}] agent_worker starting (backend={backend_name})")
            if not _CHAT_AGENT_SEMAPHORE.acquire(blocking=True):
                log.warning(f"[Agent:chat|user:{user['username']}] semaphore NOT acquired (exhausted)")
                return
            collected = []
            worker_error = ""
            from src.domains.insight.public import master_run
            _mu = master_run("chat", chat_task_id, engine=backend_name,
                            cwd=_get_chat_cwd(user["id"], repo_key, conv_id),
                            session_id=runtime_session_id,
                            attr={"repo_key": repo_key, "scene_id": conv_id,
                                  "agent_type": "chat", "user_id": user["id"],
                                  "engine_id": int(rid or 0)})
            _mu.start()
            try:
                for evt_type, data in stream_chat_agent(
                    prompt=prompt, cwd=_get_chat_cwd(user["id"], repo_key, conv_id), session_id=runtime_session_id,
                    backend_name=backend_name, user_id=user["id"],
                    account=user["username"], user_token=gitcode_token, agent_name="Chat Agent",
                    agent_label=f"[Agent:chat|user:{user['username']}]",
                    repo_key=repo_key,
                    env_extra=chat_session_env_extra(
                        user["id"], conv_id, repo_key, runtime_id=rid,
                        issue_number=(conv or {}).get("issue_number") or ""),
                ):
                    _mu.feed(evt_type, data)
                    if evt_type == "step_start":
                        log.info(f"  ▶ {data}")
                    elif evt_type == "text":
                        t = data.get("text", "") if isinstance(data, dict) else str(data)
                        if t:
                            collected.append(t)
                        log.info(f"  💬 {data[:120]}")
                    elif evt_type == "reasoning":
                        log.info(f"  🤔 {data[:120]}")
                    elif evt_type == "tool_use":
                        log.info(f"  🔧 {str(data)[:150]}")
                    elif evt_type == "step_finish":
                        log.info(f"  ✅ {data}")
                    elif evt_type == "done":
                        log.info(f"  ✅ Done: exit={data.get('exit_code')}, text_len={len(data.get('text',''))}")

                    if evt_type == "done" and isinstance(data, dict):
                        nsid = data.get("oc_session_id", "")
                        if nsid:
                            captured_session = nsid
                        done_text = data.get("text", "")
                        if done_text:
                            _worker_final_text = done_text
                        _d_errs = data.get("errors") or []
                        _d_stderr = data.get("stderr") or ""
                        if _d_errs:
                            _stream_error_detail = " ".join(str(e) for e in _d_errs) + " " + str(_d_stderr)
                        elif _d_stderr:
                            _stream_error_detail = str(_d_stderr)
                    elif evt_type == "text":
                        text_val = data.get("text", "") if isinstance(data, dict) else str(data)
                        if text_val:
                            _worker_final_text += text_val
                    loop.call_soon_threadsafe(q.put_nowait, (evt_type, data))
            except Exception as e:
                import traceback as _tb
                log.warning(f"[Agent:chat|user:{user['username']}] agent_worker EXC: {e}")
                _tb.print_exc()
                _stream_error_detail = str(e)[:500]
                loop.call_soon_threadsafe(q.put_nowait, ("error", str(e)))
            finally:
                try:
                    final_text = "".join(collected).strip()
                    if not final_text and not worker_error:
                        final_text = f"收到您的消息：「{body.message}」\n\n当前使用 {backend_name} 后端处理。"
                    if final_text:
                        _add_agent_message(conv_id, final_text, plugins=_plugins)
                        touch_conversation(conv_id)
                        if captured_session:
                            update_conversation(conv_id, runtime_session_id=captured_session)
                except Exception as e:
                    log.warning(f"[Agent:chat|user:{user['username']}] persist reply failed: {e}")
                if repo_key and _stream_error_detail:
                    _err_lower = _stream_error_detail.lower()
                    _is_401 = is_auth_401_error(_err_lower)
                    if _is_401:
                        try:
                            from src.kernel.token_service import detect_and_mark_repo_token_expired
                            _stream_error_code = detect_and_mark_repo_token_expired(repo_key) or ""
                            if _stream_error_code:
                                log.warning(f"[Agent:chat|user:{user['username']}] token expired during stream (error_code={_stream_error_code}), repo={repo_key}")
                        except Exception as _se:
                            log.warning(f"[Agent:chat|user:{user['username']}] stream post-exec 401 detect failed: {_se}")
                log.info(f"[Agent:chat|user:{user['username']}] agent_worker finished")
                if _worker_final_text:
                    try:
                        _add_agent_message(conv_id, _worker_final_text, task_id=chat_task_id, generate_status=2, plugins=_plugins)
                        touch_conversation(conv_id)
                        log.info(f"[Agent:chat|user:{user['username']}] DB saved in finally (task_id={chat_task_id}, final_text_len={len(_worker_final_text)})")
                    except Exception as _de:
                        log.warning(f"[Agent:chat|user:{user['username']}] DB save in finally failed: {_de}")
                else:
                    try:
                        add_message(conv_id, "agent", "（无返回内容）", task_id=chat_task_id, generate_status=3, plugins=_plugins)
                        touch_conversation(conv_id)
                    except Exception as _de:
                        log.warning(f"[Agent:chat|user:{user['username']}] DB save (empty) in finally failed: {_de}")
                loop.call_soon_threadsafe(q.put_nowait, None)
                _CHAT_AGENT_SEMAPHORE.release()
                _mu.finish(session_id=captured_session)

        _agent_future = loop.run_in_executor(None, agent_worker)
        await asyncio.sleep(0.1)

        yield f"data: {json.dumps({'type': '思考中', 'text': '', 'conversation_id': conv_id})}\n\n"

        final_text = ""
        _last_sse = 0.0
        while True:
            try:
                item = await asyncio.wait_for(q.get(), timeout=60)
            except asyncio.TimeoutError:
                if not final_text:
                    yield f"data: {json.dumps({'type': 'error', 'text': '⚠️ Agent 长时间无响应，未收到回复，请稍后重试。', 'conversation_id': conv_id})}\n\n"
                return
            if item is None:
                break
            evt_type, data = item
            if evt_type == "text":
                text = data.get("text", "") if isinstance(data, dict) else str(data)
                if text:
                    final_text += text
                    _last_sse = time.time()
                    yield f"data: {json.dumps({'type': '生成中', 'text': final_text, 'conversation_id': conv_id})}\n\n"
            elif evt_type == "error":
                err_msg = str(data)
                yield f"data: {json.dumps({'type': 'error', 'text': f'后端错误: {err_msg}', 'conversation_id': conv_id})}\n\n"
                return
            elif evt_type == "done":
                if not final_text:
                    done_text = data.get("text", "") if isinstance(data, dict) else ""
                    if done_text:
                        final_text = done_text
                break
            elif _last_sse and (time.time() - _last_sse) > 15:
                _last_sse = time.time()
                yield f": ping\n\n"

        if not final_text:
            final_text = f"收到您的消息：「{body.message}」\n\n当前使用 {backend_name} 后端处理。"

        _add_agent_message(conv_id, final_text, task_id=chat_task_id, generate_status=2, plugins=_plugins)
        touch_conversation(conv_id)
        await _push_reply_to_feishu(conv, user, final_text)
        if captured_session and not runtime_session_id:
            update_conversation(conv_id, runtime_session_id=captured_session)
        yield f"data: {json.dumps({'type': 'done', **_chat_done_payload(final_text, conversation_id=conv_id, task_id=chat_task_id)})}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive",
                 "X-Accel-Buffering": "no"},
    )

def _enqueue_chat(user, conv_id, message, repo_key, skill_name, skill_id, gitcode_token, image_data="", video_data="", plugins=None, file_data=""):
    from src.domains.runtime.engine.service import enqueue_task, get_execution_mode
    from src.domains.runtime.engine.engine_select import single_engine_pool_fields
    from src.api.session_store import get_or_create_agent_session
    from src.kernel.config import log as _log
    import os as _os
    cfg = _get_chat_config(user["id"])
    backend_name = cfg.get("backend", "")
    conv = get_conversation(conv_id) if conv_id else None
    _target = _resolve_chat_dispatch_target(cfg, user, repo_key,
                                            conversation_issue_id(conv))
    if _target.rejected:
        return _dispatch_rejection_receipt(_target, conv_id, reply=True)
    runtime_id = int(_target.runtime_id or 0)
    if not runtime_id:
        return _failure_receipt(CHAT_ENGINE_UNAVAILABLE_REPLY, "no_usable_engine",
                                conv_id, reply=True)
    session = get_or_create_agent_session(f"chat:{user['id']}", "chat", backend_name, runtime_id=runtime_id)

    cwd = _get_chat_cwd(user["id"], repo_key, conv_id)
    _os.makedirs(cwd, exist_ok=True)
    history = get_messages(conv_id, limit=10) if conv_id else []
    acc = _get_acc(user.get("username") or "") or {}
    _rsid = session.get("runtime_session_id") or ""
    _rsid, has_valid_session = _engine_aware_session_gate(cfg, _rsid)
    prompt, _ = _build_chat_prompt_for(cfg, user, acc, history, repo_key, conv, message,
                                       skill_name, skill_id, runtime_id=runtime_id,
                                       has_valid_session=has_valid_session,
                                       plugins=plugins)
    if image_data:
        prompt += "\n\n" + _understand_image(image_data)
    if video_data:
        prompt += "\n\n" + _understand_video(video_data)
    if file_data:
        prompt += "\n\n" + _understand_files(file_data)
    try:
        tid = enqueue_task(
            agent_session_id=session.get("id") or "",
            runtime_id=runtime_id,
            event_seq=None, issue_id=conversation_issue_id(conv),
            repo_key=repo_key or f"chat:{user['id']}", agent_type="chat", skill=skill_name or "chat",
            skill_id=skill_id,
            prompt=prompt, cwd=cwd,
            runtime_session_id=_rsid,
            event_type="chat", account=user.get("username") or "", user_id=user["id"],
            repo_gitcode_token="",
            **single_engine_pool_fields(runtime_id),
            env_extra={**chat_session_env_extra(
                          user["id"], conv_id, repo_key, runtime_id=runtime_id,
                          issue_number=(conv or {}).get("issue_number") or ""),
                       **resolve_task_server_env(runtime_id)},
        )
    except Exception as e:
        _log.warning(f"Chat enqueue failed: user={user['id']} conv={conv_id}: {e}")
        return _failure_receipt(_enqueue_failure_text(e), "CHAT_ENQUEUE_FAILED",
                                conv_id, reply=True)
    if not tid:
        _log.warning(f"Chat enqueue returned empty tid: user={user['id']} conv={conv_id}")
        return _failure_receipt(_enqueue_failure_text(), "CHAT_ENQUEUE_EMPTY",
                                conv_id, reply=True)
    _log.info(f"Chat enqueued: task={tid} user={user['id']} conv={conv_id} mode={get_execution_mode()}")
    return {"task_id": tid, "reply": "", "conversation_id": conv_id, "queued": True}

@router.post("/feedback", operation_id="chat_feedback", summary="Submit feedback", description="Submits feedback on a chat turn (seq + type + comment).")
@audited
def submit_feedback(body: FeedbackBody, user: dict = Depends(require_no_session_token)):
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        try:
            c.execute("SELECT repo_key, event_type, title, payload FROM events WHERE seq=?", (body.seq,))
            row = c.fetchone()
        except Exception:
            row = None

    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "事件未找到"})

    repo_key = row[0]
    a2a_event = {
        "type": "user_feedback",
        "source": "chat_agent",
        "target": "vod",
        "payload": {
            "source_seq": body.seq,
            "feedback_type": body.feedback_type,
            "comment": body.comment,
            "user": user["username"],
        }
    }

    from src.domains.mgmt.public import get_repo_token_with_refresh
    bot_token = get_repo_token_with_refresh(repo_key) if repo_key else ""

    return {
        "message": "反馈已提交（⚠️ 已废弃：请改用 Event 对话 POST /api/events/{seq}/chat）",
        "deprecated": True,
        "a2a_event": a2a_event,
        "bot_token_available": bool(bot_token),
    }



def _ar_engine_uid(rid) -> str:
    try:
        rid = int(rid or 0)
    except (TypeError, ValueError):
        return ""
    if not rid:
        return ""
    try:
        row = _rt.read_one_any("chat_engine_uid_by_id", (rid,))
        return (row[0] or "") if row else ""
    except Exception:
        return ""


def _chat_dedupe_backends(backends: list[dict]) -> list[dict]:
    seen: set = set()
    out: list[dict] = []
    for b in backends:
        scope = (b.get("scope") or "").strip().lower()
        nm = (b.get("name") or "").strip()
        if not nm:
            out.append(b)
            continue
        if scope == "local":
            key = f"local:{nm.lower()}#{int(b.get('runtime_id') or 0)}"
        else:
            key = f"{scope}:{nm.lower()}"
        if key in seen:
            continue
        seen.add(key)
        out.append(b)
    return out

def _chat_selected_engine(cfg: dict, backends: list[dict]) -> dict | None:
    rid = int(cfg.get("runtime_id") or 0)
    backend = (cfg.get("backend") or "").strip()
    if rid:
        for b in backends:
            if int(b.get("runtime_id") or 0) == rid:
                return b
        try:
            from src.domains.runtime.engine.instances import instance_name
            row = _rt.read_one_any("chat_engine_by_id", (rid,))
            if row and row[0]:
                ename, ver, dev, owner, cid, rscope = row
                cid = cid or 0
                rscope = (rscope or "global") if cid else "local"
                if cid:
                    ins = instance_name(ename, dev or "", cid)
                    return {"name": ins, "display_name": f"{ins} · {ename} v{ver or ''}",
                            "scope": rscope, "owner": owner or "", "runtime_id": rid,
                            "engine_uid": _ar_engine_uid(rid)}
                return {"name": ename, "display_name": f"{ename} v{ver or ''}（本机直连）",
                        "scope": "local", "owner": "", "runtime_id": rid,
                        "engine_uid": _ar_engine_uid(rid)}
        except Exception:
            pass
    if not backend:
        return None
    for b in backends:
        if b.get("name") == backend:
            return b
    for b in backends:
        if b.get("scope") == "local" and b.get("name") and b["name"].lower() == backend.lower():
            return b
    return None

def _chat_legacy_local_backends() -> list[dict]:
    from src.domains.mgmt.public import is_known_engine_name
    out = []
    try:
        for _rid, ename, ver, _hn in _rt.read_all_any("chat_local_engines_legacy"):
            if not is_known_engine_name(ename or ""):
                continue
            _label = f"{ename} v{ver or ''}"
            _label += f"（{_hn.replace('ecs-grape-', '')} 直连）" if _hn else "（本机直连）"
            out.append({"name": ename, "display_name": _label, "scope": "local",
                        "owner": _hn, "runtime_id": _rid, "engine_uid": "",
                        "status": "online", "healthy": True, "disabled": False,
                        "credential_id": 0})
    except Exception as _e:
        log.warning(f"chat config: legacy local engines unavailable: {_e}")
    return out


@router.get("/config", operation_id="chat_config_get", summary="Get chat config", description="Returns chat config (backend/settings/personal engines).")
def get_chat_config(user: dict = Depends(require_no_session_token), repo: str = ""):
    cfg = _get_chat_config(user["id"])
    from src.domains.runtime.engine.instances import instance_name
    from src.kernel.session_manager import db, db_lock
    backends = []
    engines_degraded = False
    engines_unavailable_reason = ""
    import time as _time_chat
    from src.domains.runtime.public import (derive_runtime_health, derive_local_runtime_health,
                                            query_engines_status)
    _now_chat = _time_chat.time()
    _uname = user.get("username") or ""
    try:
        _cands = []
        for _scope in ("local", "user", "repo", "global"):
            if _scope == "user":
                _st = query_engines_status(repo, "user", agent_type="chat", username=_uname,
                                           user_id=(user.get("id") or 0))
            elif _scope == "repo":
                _st = query_engines_status(repo, "repo", agent_type="chat", username=_uname,
                                           user_id=(user.get("id") or 0))
            else:
                _st = query_engines_status(repo, _scope, agent_type="chat")
            if _st.get("degraded"):
                engines_degraded = True
                if not engines_unavailable_reason:
                    engines_unavailable_reason = str(_st.get("reason") or "query_failed")
                continue
            _cands += (_st.get("engines") or [])
        if not _cands and engines_degraded:
            backends.extend(_chat_legacy_local_backends())
        _seen_rid = set()
        for e in _cands:
            _rid = int(e.get("runtime_id") or 0)
            if not _rid or _rid in _seen_rid:
                continue
            _seen_rid.add(_rid)
            _cid = int(e.get("credential_id") or 0)
            _sc = "local" if _cid == 0 else (e.get("scope") or "global")
            if _sc not in ("local", "user", "repo", "global"):
                _sc = "global"
            _status = (derive_local_runtime_health(bool(e.get("installed")), bool(e.get("healthy")))
                       if _cid == 0
                       else derive_runtime_health(e.get("status"), e.get("last_seen_at") or "", _now_chat))
            _dev = e.get("device_name") or (e.get("host_name") or "" if _cid == 0 else "")
            ins = instance_name(e.get("name") or "", _dev, _cid)
            if _sc == "local":
                _label = (e.get("name") or "")
                _label += (f"（{(e.get('host_name') or '').replace('ecs-grape-', '')} 直连）"
                           if (e.get("host_name") or "") else "（本机直连）")
                _bname = e.get("name") or ""
            else:
                _label = f"{ins} · {e.get('name') or ''}"
                _bname = ins
            backends.append({"name": _bname, "display_name": _label, "scope": _sc,
                             "owner": _dev or (e.get("owner_name") or ""),
                             "runtime_id": _rid, "engine_uid": e.get("engine_uid") or "",
                             "status": _status, "healthy": bool(e.get("healthy")),
                             "disabled": str(_status) not in ("online",),
                             "credential_id": _cid})
    except Exception as _e:
        engines_degraded = True
        if not engines_unavailable_reason:
            engines_unavailable_reason = "query_failed"
        log.warning(f"chat config: role engines unavailable ({engines_unavailable_reason}): {_e}")
        backends.extend(_chat_legacy_local_backends())
    chat_skills = []
    from src.kernel.repo_key import to_repo_key
    _rk_candidates = []
    if repo:
        from src.kernel.repo_key import repo_key_candidates
        _rk_candidates = repo_key_candidates(repo)
    try:
        _uid = str(user["id"])
        for r in _rt.read_all_any("chat_skills_all"):
            _sk, _dn, _desc, _path, _scope, _owner = r
            _scope = _scope or ""
            if _scope == "official":
                pass
            elif _scope == "user" and str(_owner) == _uid:
                pass
            elif _scope == "repo" and _rk_candidates and str(_owner) in _rk_candidates:
                pass
            else:
                continue
            chat_skills.append({"name": _sk, "display_name": _dn or _sk, "description": _desc,
                                "skill_path": _path or _sk, "scope": _scope})
    except Exception as _e:
        log.warning(f"chat config: skills unavailable: {_e}")

    _inst = _active_im_installation(user["id"])
    im_provider = str((_inst or {}).get("channel_type", "") or "").strip().lower()
    if im_provider not in _IM_PROVIDERS:
        im_provider = "feishu"
    _user_installs = _user_im_installations(user["id"])

    def _im_echo(provider: str) -> dict:
        entry = _user_installs.get(provider) or {}
        cfg = entry.get("config") or {}
        app_id = str(cfg.get("app_id", "") or "")
        secret = str(cfg.get("app_secret", "") or "")
        echo_app_id = app_id
        if provider in ("slack", "telegram") and app_id:
            echo_app_id = "********"
        return {
            "connected": bool(app_id),
            "app_id": echo_app_id,
            "app_secret_exists": bool(secret),
            "installation_status": str(entry.get("status", "") or ""),
        }

    skill_scope = cfg.get("skill_scope", "")
    if not skill_scope and cfg.get("skill_id"):
        try:
            row = _rt.read_one_any("chat_skill_scope_by_id", (cfg["skill_id"],))
            skill_scope = row[0] if row else ""
        except Exception:
            pass

    backends = _chat_dedupe_backends(backends)
    selected_engine = _chat_selected_engine(cfg, backends)

    return {
        "backend": {
            "type": cfg.get("backend", ""),
        },
        "bound": bool(cfg.get("bound", True)),
        "reason": cfg.get("reason", "") or "",
        "selectedEngine": selected_engine,
        "skill": cfg.get("skill", ""),
        "skill_id": cfg.get("skill_id", 0) or 0,
        "skill_scope": skill_scope,
        "plugins": cfg.get("plugins", []) or [],
        "_backends": backends,
        "engines_degraded": engines_degraded,
        "degraded": engines_degraded,
        "engines_unavailable_reason": engines_unavailable_reason,
        "_skills": chat_skills,
        "im": {
            "provider": im_provider,
            "feishu": _im_echo("feishu"),
            "wecom": _im_echo("wecom"),
            "dingtalk": _im_echo("dingtalk"),
            "slack": _im_echo("slack"),
            "telegram": _im_echo("telegram"),
            "wechat": _im_echo("wechat"),
        }
    }

def _purge_chat_im_binding(user_id: int, gitcode_user: str, old_app_id: str,
                            provider: str = "feishu") -> None:
    if not old_app_id:
        return
    from datetime import datetime as _dt
    from src.kernel.session_manager import db as _db, db_lock as _db_lock
    try:
        other_refs = 0
        try:
            other_refs = mgmt_public.installation_other_refs_any(old_app_id, str(user_id))
        except Exception as e:
            log.warning(f"Chat IM: installation ref check failed: {e}")
        _now = _dt.now().isoformat()
        is_feishu = (provider or "feishu").strip().lower() == "feishu"
        from src.kernel.domain_read import mgmt_lib as _mgmt_lib_ct
        _mg_ct = _mgmt_lib_ct(foreign_only=True)
        _um_via_lib = False
        _res_ct: dict = {}
        if _mg_ct is not None and is_feishu:
            try:
                from src.kernel import cross_write as _xw_ct
                if other_refs == 0:
                    _res_ct = _xw_ct.submit(
                        "mgmt", "user_mapping_feishu_clear",
                        _xw_ct.unique_key(f"um-clear-app:{old_app_id}"), {"app_id": old_app_id},
                        lambda: _mg_ct.clear_user_mapping_feishu(app_id=old_app_id))
                    _um_via_lib = True
                elif gitcode_user:
                    _res_ct = _xw_ct.submit(
                        "mgmt", "user_mapping_feishu_clear",
                        _xw_ct.unique_key(f"um-clear-user:{user_id}"), {"user_id": str(user_id)},
                        lambda: _mg_ct.clear_user_mapping_feishu(user_id=str(user_id)))
                    _um_via_lib = True
                if _um_via_lib and _res_ct.get("status") == "failed":
                    log.warning(f"Chat IM: user mapping clear queued for retry: {_res_ct.get('error')}")
            except Exception as _e_ct:
                _um_via_lib = False
                log.warning(f"Chat IM: user mapping clear via lib failed, fallback to owner primitive: {_e_ct}")
        if not _um_via_lib:
            if other_refs == 0:
                if is_feishu:
                    mgmt_public.clear_user_mapping_feishu_any(app_id=old_app_id, updated_at=_now)
            elif gitcode_user and is_feishu:
                mgmt_public.clear_user_mapping_feishu_any(user_id=str(user_id), updated_at=_now)

        _rt.exec_any("conversation_delete_by_im", (old_app_id,))
        _rt.exec_any("repo_im_delete_by_app", (old_app_id,))
        _rt.exec_any("bot_seen_delete_by_app", (old_app_id,))
        _ot_via_lib = False
        if is_feishu and _mg_ct is not None:
            try:
                from src.kernel import cross_write as _xw_ot
                _res_ot = _xw_ot.submit(
                    "mgmt", "feishu_onboard_task_delete",
                    _xw_ot.unique_key(f"onboard-task-delete:{old_app_id}"), {"app_id": old_app_id},
                    lambda: _mg_ct.delete_feishu_onboard_task(old_app_id))
                _ot_via_lib = True
                if _res_ot.get("status") == "failed":
                    log.warning(f"Chat IM: feishu_onboard_task delete queued for retry: "
                                f"{_res_ot.get('error')}")
            except Exception as _e_ot:
                _ot_via_lib = False
                log.warning(f"Chat IM: feishu_onboard_task delete via lib failed, fallback: {_e_ot}")
        if is_feishu and not _ot_via_lib:
            mgmt_public.delete_feishu_onboard_task_any(old_app_id)
        log.info(f"Chat IM: unbound old app_id={_safe_im_app_ref(old_app_id, provider)} provider={provider} user={user_id} (other_refs={other_refs})")
    except Exception as e:
        log.warning(f"Chat IM: unbind cleanup failed: {e}")

@router.put("/config", operation_id="chat_config_update", summary="Update chat config", description="Updates chat config.")
@audited
async def update_chat_config(body: dict, request: Request,
                             user: dict = Depends(require_no_session_token), repo: str = ""):
    im = body.get("im", {})
    provider = str(im.get("provider") or "").strip().lower()
    if provider and provider not in _IM_PROVIDERS:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"暂不支持该 IM 渠道：{provider}（当前支持 feishu / dingtalk / wecom / slack / telegram / wechat）"})
    channel = im.get(provider) if provider else None
    if channel is None and not provider:
        if "feishu" in im:
            provider, channel = "feishu", im["feishu"]
        elif "dingtalk" in im:
            provider, channel = "dingtalk", im["dingtalk"]
    if provider and channel is None:
        channel = {"app_id": im.get("app_id", ""), "app_secret": im.get("app_secret", "")}
    if not isinstance(channel, dict):
        channel = {}
    if str(channel.get("app_id") or "") == "********":
        channel = dict(channel)
        channel["app_id"] = str((_get_provider_installation(user["id"], provider).get("config") or {}).get("app_id", "") or "")
    if provider == "telegram" and channel.get("app_id") and not channel.get("app_secret"):
        channel = dict(channel)
        channel["app_secret"] = channel["app_id"]
    if provider == "wechat" and channel.get("app_id") and not channel.get("app_secret"):
        _wechat_existing_cfg = {}
        try:
            _wechat_existing_cfg = (_get_provider_installation(user["id"], "wechat") or {}).get("config") or {}
        except Exception as _e:
            log.warning(f"Chat IM: wechat existing installation read failed: {_e}")
            _wechat_existing_cfg = {}
        _wechat_token = str(_wechat_existing_cfg.get("bot_token") or "")
        if not _wechat_token or _wechat_token == str(_wechat_existing_cfg.get("app_id") or ""):
            channel = dict(channel)
            channel["app_secret"] = channel["app_id"]
    channel_hit = ("im" in body) and bool(provider) and (("feishu" in im) or ("dingtalk" in im) or "provider" in im)
    explicit_unbind = channel_hit and not channel.get("app_id")
    kwargs = {}
    _hit_prov = provider or "feishu"
    if channel_hit:
        _old_inst = _get_provider_installation(user["id"], _hit_prov)
        if explicit_unbind and not str(((_old_inst or {}).get("config") or {}).get("app_id", "") or ""):
            _old_inst = _active_im_installation(user["id"])
    else:
        _old_inst = _active_im_installation(user["id"])
    old_app_id = str((_old_inst.get("config") or {}).get("app_id", "") or "")
    old_channel = str((_old_inst or {}).get("channel_type", "") or "").strip().lower()
    if old_channel not in _IM_PROVIDERS:
        old_channel = _hit_prov if channel_hit else "feishu"

    if channel.get("app_id"):
        app_id = channel["app_id"]
        _holders = mgmt_public.installation_holders_any(app_id)
        if any(str(r[0]) == "repo" for r in _holders):
            raise HTTPException(status_code=400, detail={"code": 400, "message": "该凭证已被 VOD Agent 使用，不能同时绑定 Chat Agent 和 VOD Agent"})
        if any(str(r[0]) == "user" and str(r[1]) != str(user["id"]) for r in _holders):
            raise HTTPException(status_code=400, detail={"code": 400, "message": "该凭证已被其他用户使用，不能重复绑定"})

        if old_app_id and old_app_id != app_id:
            _rt.exec_any("conversation_delete_by_im", (old_app_id,))
            log.info(f"Chat IM: replaced old app_id={_safe_im_app_ref(old_app_id, old_channel)} "
                     f"with new app_id={_safe_im_app_ref(app_id, provider)}")
        log.info(f"Chat IM: saved im config for user={user['id']} provider={provider} "
                 f"app_id={_safe_im_app_ref(app_id, provider)}")
    elif explicit_unbind:
        kwargs["im_app_secret"] = ""
    if channel.get("app_secret") and channel["app_secret"] != "********":
        kwargs["im_app_secret"] = channel["app_secret"]

    if body.get("backend") is not None and body["backend"] != "":
        _be = body["backend"]
        if not isinstance(_be, str):
            raise HTTPException(status_code=400, detail={"code": 400, "message": "backend 必须为字符串"})
        kwargs["backend"] = _be
    _uid_applied = False
    _body_uid = body.get("engine_uid")
    if isinstance(_body_uid, str) and _body_uid.strip():
        from src.kernel.engine_uid import is_uid_str
        from src.domains.mgmt.public import get_runtime_id_by_engine_uid
        _u = _body_uid.strip().lower()
        if is_uid_str(_u):
            try:
                _rid_by_uid = get_runtime_id_by_engine_uid(_u)
            except Exception:
                _rid_by_uid = None
            if _rid_by_uid:
                kwargs["runtime_id"] = int(_rid_by_uid)
                _uid_applied = True
    if not _uid_applied and body.get("runtime_id") is not None:
        kwargs["runtime_id"] = body["runtime_id"]
    _rid_sel = kwargs.get("runtime_id")
    if _rid_sel is not None:
        try:
            from src.domains.runtime.engine.engine_select import engine_allows_role
            if int(_rid_sel or 0) and not engine_allows_role(int(_rid_sel), "chat"):
                raise HTTPException(status_code=400, detail={
                    "code": 400,
                    "error_code": "ENGINE_ROLE_MISMATCH",
                    "message": "该引擎未开启 Chat 角色（engine_capabilities 无 chat/all），不能作为 Chat 执行引擎",
                })
        except HTTPException:
            raise
        except Exception as _e:
            log.warning(f"chat config: chat-role check itself errored, save allowed: {_e}")
    if body.get("skill_id") is not None:
        skill_id = body["skill_id"]
        skill_name = ""
        skill_scope = ""
        if skill_id:
            from src.domains.mgmt.public import get_skill_by_id
            _sk = get_skill_by_id(skill_id)
            if _sk:
                skill_name = _sk.get("skill_name") or ""
                skill_scope = _sk.get("scope") or ""
            else:
                skill_id = 0
        kwargs["skill"] = skill_name
        kwargs["skill_id"] = skill_id
        kwargs["skill_scope"] = skill_scope
    elif body.get("skill") is not None:
        if not isinstance(body["skill"], str):
            raise HTTPException(status_code=400, detail={"code": 400, "message": "skill 必须为字符串"})
        kwargs["skill"] = body["skill"]
        skill_name = body["skill"]
        skill_scope = body.get("skill_scope", "")
        skill_id = 0
        if skill_name:
            def _find_skill(scope, owner_id=""):
                if owner_id:
                    row = _rt.read_one_any("chat_skill_id_scope_owner",
                                           (skill_name, scope, owner_id))
                else:
                    row = _rt.read_one_any("chat_skill_id_scope", (skill_name, scope))
                return row[0] if row else 0

            if skill_scope == "repo" and repo:
                from src.kernel.repo_key import to_repo_key
                skill_id = _find_skill("repo", to_repo_key(repo))
            elif skill_scope == "user":
                skill_id = _find_skill("user", str(user["id"]))
            elif skill_scope == "official":
                skill_id = _find_skill("official")
            else:
                if repo:
                    from src.kernel.repo_key import to_repo_key
                    skill_id = _find_skill("repo", to_repo_key(repo))
                if not skill_id:
                    skill_id = _find_skill("user", str(user["id"]))
                if not skill_id:
                    skill_id = _find_skill("official")
        kwargs["skill_id"] = skill_id
        kwargs["skill_scope"] = skill_scope
    if body.get("plugins") is not None:
        _plugins_raw = body["plugins"]
        if not isinstance(_plugins_raw, list) or any(not isinstance(p, str) for p in _plugins_raw):
            raise HTTPException(status_code=400, detail={"code": 400, "message": "plugins 必须为字符串数组"})
        kwargs["plugins"] = _normalize_plugins(_plugins_raw)
    _set_chat_config(user["id"], **kwargs)

    if explicit_unbind and old_app_id:
        _purge_provider = old_channel
        if _purge_provider not in _IM_PROVIDERS:
            _purge_provider = "feishu"
        _purge_chat_im_binding(user["id"], user.get("username", ""), old_app_id, provider=_purge_provider)

    _new_app = str(channel.get("app_id") or "")
    if _new_app and old_app_id and old_app_id != _new_app:
        try:
            from src.kernel.session_manager import bind_feishu_identity
            bind_feishu_identity(user["id"], open_id="", app_id=_new_app)
            log.info(f"Chat IM: app changed {_safe_im_app_ref(old_app_id, old_channel)} -> "
                     f"{_safe_im_app_ref(_new_app, provider)}, reconciled unified_user_mapping (open_id cleared)")
        except Exception as e:
            log.warning(f"Chat IM: reconcile unified_user_mapping failed: {e}")

    _inst_problem = ""
    try:
        from src.domains.runtime.im.engine_wiring import revoke_installation, sync_installation
        _uid = str(user["id"])
        _old_channel = old_channel
        _revoke_app = old_app_id
        if explicit_unbind and not _revoke_app:
            try:
                _still_active = _get_provider_installation(user["id"], _old_channel) or {}
                _revoke_app = str((_still_active.get("config") or {}).get("app_id", "") or "")
            except Exception:
                _revoke_app = ""
        if explicit_unbind and _revoke_app:
            if not revoke_installation("user", owner_user_id=_uid, app_id=_revoke_app,
                                       channel_type=_old_channel):
                _inst_problem = "渠道安装未撤销（revoke 未命中）"
        elif _new_app:
            _extra = None
            if (provider or "") == "slack":
                _extra = {"bot_token": _new_app}
                _app_token = kwargs.get("im_app_secret", "") or ""
                if _app_token:
                    _extra["app_token"] = _app_token
            elif (provider or "") == "telegram":
                _extra = {"bot_token": _new_app}
            elif (provider or "") == "wechat":
                _wechat_secret = kwargs.get("im_app_secret", "") or ""
                if _wechat_secret and _wechat_secret != _new_app:
                    _extra = {"bot_token": _wechat_secret}
            if not sync_installation("user", owner_user_id=_uid, app_id=_new_app,
                                     app_secret=kwargs.get("im_app_secret", "") or "",
                                     channel_type=provider or "feishu",
                                     extra_config=_extra):
                _inst_problem = "渠道安装未写入（grape_t_channel_installation）"
        if _new_app and old_app_id and old_app_id != _new_app:
            if not revoke_installation("user", owner_user_id=_uid, app_id=old_app_id,
                                       channel_type=_old_channel):
                log.warning(f"Chat IM: revoke old installation missed (user={user['id']} "
                            f"app={_safe_im_app_ref(old_app_id, _old_channel)})")
    except Exception as e:
        log.warning(f"Chat IM: sync grape_t_channel_installation failed: {e}")
        _inst_problem = f"{type(e).__name__}: {e}"
    if _inst_problem:
        log.error(f"Chat IM: installation write failed user={user['id']} "
                  f"provider={_hit_prov}: {_inst_problem}")
        raise HTTPException(status_code=502, detail={
            "code": 502,
            "message": "IM 渠道配置未保存成功：服务端安装记录写入失败，请重试；若持续失败请联系管理员",
            "reason": _inst_problem,
        })

    if channel_hit:
        try:
            from src.domains.mgmt.public import log_audit as auth_audit
            _ip = ""
            try:
                _ip = (request.client.host if request.client else "") or ""
            except Exception:
                _ip = ""
            auth_audit(
                "im_installation_change",
                user_id=int(user["id"]),
                operator_id=int(user["id"]),
                ip=_ip,
                detail={"action": "unbind" if explicit_unbind else "credential_save",
                        "provider": _hit_prov,
                        "app_ref": _safe_im_app_ref(channel.get("app_id", "") or "", _hit_prov),
                        "scope": "repo" if repo else "user",
                        "repo": repo or ""},
            )
        except Exception as _ae:
            log.warning(f"Chat IM audit log failed: {_ae}")

    return {"message": "配置已更新"}

def _chat_model_retry_max() -> int:
    try:
        return max(0, int(os.environ.get("GRAPE_CHAT_MODEL_RETRY_MAX", "1") or 1))
    except (TypeError, ValueError):
        return 1


def _format_chat_failure_text(enqueue_tid: str) -> str:
    try:
        from src.domains.runtime.engine.service import get_task, friendly_failure_hint
        tk = get_task(enqueue_tid) or {}
        hint, action = friendly_failure_hint(tk)
    except Exception:
        hint, action = "任务执行失败", "请稍后重试，必要时联系管理员查看 worker 日志"
    return f"查询失败：{hint}；{action}"


_EMPTY_RESULT_TEXT = "本轮未生成答复（引擎返回了空结果），请重试或检查引擎配置"


def _normalize_chat_result(text: str) -> tuple[str, dict | None]:
    from src.domains.runtime.engine.result_display import normalize_chat_result
    return normalize_chat_result(text)


def _add_agent_message(conv_id: str, text: str, *, task_id: str = "",
                       generate_status: int = None, plugins=None) -> int:
    display, structured = _normalize_chat_result(text)
    return add_message(conv_id, "agent", display, task_id=task_id,
                       generate_status=generate_status, plugins=plugins,
                       structured_result=structured)


def _chat_done_payload(text: str, **extra) -> dict:
    display, structured = _normalize_chat_result(text)
    payload = {"text": display, **extra}
    if structured is not None:
        payload["structured_result"] = structured
    return payload


def _parse_structured_column(raw) -> dict | None:
    if not raw:
        return None
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return None
    return value if isinstance(value, dict) else None


def _persist_stopped_reply(conv_id: str, chat_task_id: str, text: str, plugins, source: str) -> None:
    try:
        _add_agent_message(conv_id, text, task_id=chat_task_id,
                           generate_status=GEN_STATUS_STOPPED, plugins=plugins)
        touch_conversation(conv_id)
        log.info(f"[Chat submit {source}] task stopped, saved partial output "
                 f"task_id={chat_task_id} len={len(text)}")
    except Exception as _de:
        log.warning(f"[Chat submit {source}] stopped DB save failed: {_de}")


@router.post("/submit", operation_id="chat_submit", summary="Submit (task scenario)", description="Submits a chat query and immediately returns {task_id, conversation_id, status}; the agent runs in the background.")
@audited
async def chat_submit(body: ChatMessage, user: dict = Depends(require_no_session_token)):
    _capture_chat_main_loop()
    from src.api.chat_task_manager import ChatTaskManager
    from src.api.deps import get_user_token_for_repo

    conv_id = body.conversation_id
    if conv_id:
        conv = _require_live_conversation(conv_id, user)
    else:
        conv_id = _create_conversation_or_http_error(user["id"], body.repo_key)
    conv = get_conversation(conv_id)
    _auto_title(conv, body.message)

    import uuid as _uuid
    chat_task_id = "chat_" + _uuid.uuid4().hex[:12]

    cfg = _get_chat_config(user["id"])
    backend_name = cfg.get("backend", "")
    skill_name = cfg.get("skill", "") or "chat"
    skill_id = cfg.get("skill_id", 0) or 0
    repo_key = conv.get("repo_key", "") if conv else body.repo_key

    _plugins = _resolve_effective_plugins(body.plugins, cfg)
    _plugin_warnings = _validate_plugins(_plugins, repo_key)

    _dispatch = _resolve_chat_dispatch_target(cfg, user, repo_key)
    if _dispatch.rejected:
        _reply = _dispatch.error
        add_message(conv_id, "agent", _reply, task_id=chat_task_id,
                    generate_status=3, plugins=_plugins)
        await _push_reply_to_feishu(conv, user, _reply)
        return _dispatch_rejection_receipt(_dispatch, conv_id, task_id="",
                                           error_field=True)

    message_id = add_message(conv_id, "user", body.message + _build_image_markers(_save_chat_images(body.image_data, conv_id)) + _build_file_markers(_save_chat_files(body.file_data, conv_id)), task_id=chat_task_id, generate_status=1)
    mark_task_processing_by_conversation(conv_id)

    acc = _get_acc(user["username"]) or {}
    history = get_messages(conv_id, limit=20)
    from src.api.deps import get_user_token_for_repo
    user_token = get_user_token_for_repo(repo_key, user["username"], user_id=user["id"])
    gitcode_token = _resolve_gitcode_token(user_token, repo_key)

    prompt, runtime_session_id = _build_chat_prompt_for(cfg, user, acc, history, repo_key, conv, body.message,
                                                        skill_name, skill_id, backend_name=backend_name,
                                                        plugins=_plugins)

    log.info(f"Chat submit: backend={backend_name or '(none)'}, skill={skill_name}, "
             f"has_token={bool(gitcode_token)}, user_msg={body.message[:100]}")

    if body.image_data:
        prompt += "\n\n" + _understand_image(body.image_data)

    if body.file_data:
        prompt += "\n\n" + _understand_files(body.file_data)

    _video_data = body.video_data

    from src.domains.runtime.engine.service import EXEC_MODE_DIRECT, runtime_credential_id
    rid = int(_dispatch.runtime_id or 0)
    cid = runtime_credential_id(rid)
    kind = _dispatch.kind or ""
    if _chat_local_direct_blocked(rid, cid):
        _raise_local_direct_disabled()

    cwd = _get_chat_cwd(user["id"], repo_key, conv_id)

    if kind == EXEC_MODE_DIRECT:
        def agent_fn():
            from src.domains.runtime.engine.executor import stream_chat_agent
            from src.domains.insight.public import master_run
            _final_text = ""
            _new_sid = ""
            _ctm_error_detail = ""
            _last_error = ""
            _ctm_started = time.time()
            _mu = master_run("chat", chat_task_id, engine=backend_name, cwd=cwd,
                            attr={"repo_key": repo_key, "scene_id": conv_id,
                                  "agent_type": "chat", "user_id": user["id"],
                                  "engine_id": int(rid or 0)})
            _mu.start()
            if _video_data:
                yield ("step_start", "正在分析视频，可能需要 30-60 秒...")
                _vdesc = _understand_video(_video_data)
                if _vdesc:
                    prompt_with_video = prompt + "\n\n" + _vdesc
                else:
                    prompt_with_video = prompt
                yield ("step_finish", "视频分析完成")
            else:
                prompt_with_video = prompt
            try:
                for evt_type, data in stream_chat_agent(
                    prompt=prompt_with_video, cwd=cwd, session_id=runtime_session_id,
                    backend_name=backend_name, user_id=user["id"],
                    account=user["username"], user_token=gitcode_token,
                    agent_name="Chat Agent",
                    agent_label=f"[Agent:chat|user:{user['username']}]",
                    repo_key=repo_key,
                    env_extra=chat_session_env_extra(
                        user["id"], conv_id, repo_key, runtime_id=rid,
                        issue_number=(conv or {}).get("issue_number") or ""),
                    model_retry_max=_chat_model_retry_max(),
                ):
                    _recalled, _stop_requested = get_task_stop_state(chat_task_id)
                    if _recalled:
                        log.info(f"[Chat submit] task recalled, break direct generation "
                                 f"task_id={chat_task_id}")
                        break
                    if _stop_requested:
                        log.info(f"[Chat submit] task stopped by user, break direct generation "
                                 f"task_id={chat_task_id}")
                        break
                    _mu.feed(evt_type, data)
                    if evt_type == "text":
                        text = data if isinstance(data, str) else (
                            data.get("text", "") if isinstance(data, dict) else str(data))
                        if text:
                            _final_text += text
                            yield ("text", text)
                    elif evt_type == "done":
                        if isinstance(data, dict):
                            done_text = data.get("text", "")
                            if done_text and not _final_text:
                                _final_text = done_text
                            nsid = data.get("oc_session_id", "")
                            if nsid:
                                _new_sid = nsid
                            _d_errs = data.get("errors") or []
                            _d_stderr = data.get("stderr") or ""
                            if _d_errs:
                                _ctm_error_detail = " ".join(str(e) for e in _d_errs) + " " + str(_d_stderr)
                            elif _d_stderr:
                                _ctm_error_detail = str(_d_stderr)
                        # ：session 重试后仍无文本 → 三分类专属提示，
                        # 不再把上游原文（如「模型不响应」）直接当作最终回复。
                        _done_payload = _chat_done_payload(_final_text)
                        if not _final_text and (_last_error or _ctm_error_detail):
                            _elapsed_ms = int((time.time() - _ctm_started) * 1000)
                            try:
                                from src.domains.runtime.engine.model_failure import (
                                    classify_model_failure, format_user_message, log_failure)
                                _mf_done = classify_model_failure(
                                    (_ctm_error_detail or _last_error),
                                    data.get("exit_code") if isinstance(data, dict) else None)
                                log_failure(
                                    _mf_done, session_id=chat_task_id, model=backend_name,
                                    elapsed_ms=_elapsed_ms, source="chat_submit")
                                _final_text = format_user_message(
                                    _mf_done, elapsed_ms=_elapsed_ms, model=backend_name)
                                _done_payload = _chat_done_payload(
                                    _final_text,
                                    error_code=_mf_done.get("category"),
                                    category=_mf_done.get("category"),
                                    upstream_status=_mf_done.get("upstream_status"),
                                    elapsed_ms=_elapsed_ms,
                                    retryable=_mf_done.get("retryable"))
                            except Exception as _mfe:
                                log.warning(f"[Chat submit] model failure classify failed: {_mfe}")
                                _final_text = _last_error
                                _done_payload = _chat_done_payload(_final_text)
                        yield ("done", _done_payload)
                    elif evt_type == "error":
                        _last_error = str(data)
                        _ctm_error_detail = str(data)[:500]
                        try:
                            from src.domains.runtime.engine.model_failure import (
                                classify_model_failure, format_user_message)
                            _mf_err = classify_model_failure(_last_error)
                            yield ("error", {
                                "text": format_user_message(
                                    _mf_err, model=backend_name),
                                "error_code": _mf_err.get("category"),
                                "category": _mf_err.get("category"),
                                "upstream_status": _mf_err.get("upstream_status"),
                                "retryable": _mf_err.get("retryable"),
                            })
                        except Exception:
                            yield ("error", str(data))
                    else:
                        yield (evt_type, data)
            finally:
                _stopped = _is_task_stopped(chat_task_id)
                if repo_key and _ctm_error_detail:
                    _err_lower = _ctm_error_detail.lower()
                    _is_401 = is_auth_401_error(_err_lower)
                    if _is_401:
                        try:
                            from src.kernel.token_service import detect_and_mark_repo_token_expired
                            _ctm_error_code = detect_and_mark_repo_token_expired(repo_key) or ""
                            if _ctm_error_code:
                                log.warning(f"[Chat submit] token expired (error_code={_ctm_error_code}), repo={repo_key}")
                        except Exception as _ce:
                            log.warning(f"[Chat submit] 401 detect failed: {_ce}")
                if is_task_recalled(chat_task_id):
                    log.info(f"[Chat submit] task recalled, skip DB save task_id={chat_task_id}")
                elif _stopped:
                    _persist_stopped_reply(conv_id, chat_task_id, _final_text, _plugins, "direct")
                elif _final_text:
                    try:
                        _add_agent_message(conv_id, _final_text,
                                           task_id=chat_task_id, generate_status=GEN_STATUS_DONE, plugins=_plugins)
                        touch_conversation(conv_id)
                        log.info(f"[Chat submit] DB saved task_id={chat_task_id} len={len(_final_text)}")
                    except Exception as _de:
                        log.warning(f"[Chat submit] DB save failed: {_de}")
                else:
                    log.warning(
                        f"[Chat submit] empty final text task_id={chat_task_id} conv={conv_id} "
                        f"repo={repo_key} detail={(_ctm_error_detail or '(no engine detail)')[:300]}")
                    try:
                        add_message(conv_id, "agent", "（无返回内容）",
                                    task_id=chat_task_id, generate_status=GEN_STATUS_FAILED, plugins=_plugins)
                        touch_conversation(conv_id)
                    except Exception as _de:
                        log.warning(f"[Chat submit] DB save (empty) failed: {_de}")
                _mu.finish(session_id=_new_sid)
                if _final_text and not is_task_recalled(chat_task_id) and not _stopped:
                    try:
                        import asyncio as _aio
                        _dispatch_push_to_main_loop(_push_reply_to_feishu(conv, user, _final_text))
                    except Exception:
                        pass
                if _new_sid and not runtime_session_id:
                    try:
                        update_conversation(conv_id, runtime_session_id=_new_sid)
                    except Exception:
                        pass
            if _stopped:
                yield ("cancelled", {"text": _final_text, "cause": "stop"})

        ChatTaskManager.submit(chat_task_id, conv_id, user["id"], user["username"], agent_fn)
    else:
        from src.domains.runtime.engine.service import enqueue_task
        from src.domains.runtime.engine.engine_select import single_engine_pool_fields
        from src.api.session_store import get_or_create_agent_session
        session = get_or_create_agent_session(f"chat:{user['id']}", "chat", backend_name, runtime_id=rid)
        try:
            enqueue_tid = enqueue_task(
                agent_session_id=session.get("id") or "",
                runtime_id=rid,
                event_seq=None, issue_id=conversation_issue_id(conv),
                repo_key=repo_key or f"chat:{user['id']}", agent_type="chat",
                skill=skill_name or "chat",
                skill_id=skill_id,
                prompt=prompt, cwd=cwd,
                runtime_session_id=runtime_session_id,
                event_type="chat",
                account=user.get("username") or "", user_id=user["id"],
                repo_gitcode_token="",
                **single_engine_pool_fields(rid),
                env_extra={**chat_session_env_extra(
                              user["id"], conv_id, repo_key, runtime_id=rid,
                              issue_number=(conv or {}).get("issue_number") or ""),
                           **resolve_task_server_env(rid)},
            )
        except Exception as e:
            _err = _enqueue_failure_text(e)
            _record_enqueue_failure(conv_id, _err, task_id=chat_task_id,
                                    plugins=_plugins,
                                    log_ctx="Chat submit enqueue failed")
            return _failure_receipt(_err, "CHAT_ENQUEUE_FAILED", conv_id,
                                    task_id=chat_task_id, error_field=True)
        if not enqueue_tid:
            _err = _enqueue_failure_text()
            _record_enqueue_failure(conv_id, _err, task_id=chat_task_id,
                                    plugins=_plugins,
                                    log_ctx="Chat submit enqueue empty tid")
            return _failure_receipt(_err, "CHAT_ENQUEUE_EMPTY", conv_id,
                                    task_id=chat_task_id, error_field=True)
        log.info(f"Chat submit enqueued: enqueue_tid={enqueue_tid} chat_task_id={chat_task_id}")
        _CHAT_ENQUEUE_MAP[chat_task_id] = enqueue_tid

        def remote_agent_fn():
            import time as _t
            from src.domains.runtime.engine.service import get_task
            _final_text = ""
            last_seq = 0
            _stopped = False
            _recalled = False
            while True:
                _t.sleep(0.5)
                _recalled, _stop_requested = get_task_stop_state(chat_task_id)
                if _recalled:
                    _terminate_chat_task(chat_task_id, reason="用户撤回消息，终止执行",
                                         cancel_local=False)
                    log.info(f"[Chat submit remote] task recalled, cancelled remote task "
                             f"enqueue_tid={enqueue_tid} chat_task_id={chat_task_id}")
                    break
                if _stop_requested:
                    _stopped = True
                    try:
                        _partial_task = get_task(enqueue_tid) or {}
                        _final_text = str(_partial_task.get("result_text") or "") or _final_text
                    except Exception as _rce:
                        log.warning(f"[Chat submit remote] read partial output failed: {_rce}")
                    _terminate_chat_task(chat_task_id, reason="用户停止生成",
                                         cancel_local=False)
                    log.info(f"[Chat submit remote] task stopped by user, cancelled remote task "
                             f"enqueue_tid={enqueue_tid} chat_task_id={chat_task_id}")
                    break
                tk = get_task(enqueue_tid)
                if tk and tk.get("status") in ("completed", "failed", "cancelled"):
                    _final_text = tk.get("result_text") or ""
                    if not _final_text and tk.get("status") == "completed":
                        _final_text = _EMPTY_RESULT_TEXT
                    elif tk.get("status") == "failed":
                        _final_text = _format_chat_failure_text(enqueue_tid)
                    elif tk.get("status") == "cancelled":
                        _stopped = True
                    break
            if _recalled or is_task_recalled(chat_task_id):
                log.info(f"[Chat submit remote] task recalled, skip DB save task_id={chat_task_id}")
                return
            if _stopped:
                _persist_stopped_reply(conv_id, chat_task_id, _final_text, _plugins, "remote")
                yield ("cancelled", {"text": _final_text, "cause": "stop"})
                return
            try:
                _add_agent_message(conv_id, _final_text,
                                   task_id=chat_task_id, generate_status=GEN_STATUS_DONE, plugins=_plugins)
                touch_conversation(conv_id)
            except Exception as _de:
                log.warning(f"[Chat submit remote] DB save failed: {_de}")
            try:
                import asyncio as _aio
                _dispatch_push_to_main_loop(_push_reply_to_feishu(conv, user, _final_text))
            except Exception:
                pass
            yield ("done", _chat_done_payload(_final_text))

        ChatTaskManager.submit(chat_task_id, conv_id, user["id"], user["username"], remote_agent_fn)

    return {"task_id": chat_task_id, "conversation_id": conv_id, "status": "running",
            "message_id": message_id, "plugins": _plugins,
            "plugin_warnings": _plugin_warnings}

@router.get("/task/{task_id}/stream", operation_id="chat_task_stream", summary="Async task stream", description="SSE subscribe to task output: replays the buffer then appends live events; DB fallback for finished tasks.")
async def chat_task_stream(task_id: str, user: dict = Depends(require_no_session_token)):
    from src.api.chat_task_manager import ChatTaskManager

    loop = asyncio.get_running_loop()
    q, task = ChatTaskManager.subscribe(task_id, loop)

    if not q:
        from src.kernel.config import get_chat_stream_timeout, CHAT_STREAM_HEARTBEAT_INTERVAL as _hb_interval

        async def _poll_db_stream():
            import time as _t
            conv_id = ""
            timeout_s = get_chat_stream_timeout()
            yield f"data: {json.dumps({'type': '思考中', 'text': ''})}\n\n"
            deadline = _t.time() + timeout_s
            last_heartbeat = _t.time()
            while _t.time() < deadline:
                try:
                    rows = [r for r in _rt.read_all_any("messages_by_task", (task_id,))]
                except Exception as _e:
                    log.debug(f"chat stream db poll failed: {_e}")
                    rows = []
                if not rows:
                    yield f"data: {json.dumps({'type': 'error', 'text': '任务不存在', 'task_id': task_id})}\n\n"
                    return
                has_agent = any(r[1] in _AGENT_ROLES for r in rows)
                if has_agent:
                    for r in rows:
                        if r[1] in _AGENT_ROLES:
                            content = r[3] or ""
                            conv_id = r[4] or ""
                            evt_type, _err = _status_from_generate_status(r[2])
                            _payload = {'type': evt_type, 'text': content,
                                        'conversation_id': conv_id, 'task_id': task_id}
                            _structured = _parse_structured_column(
                                r[6] if len(r) > 6 else None)
                            if _structured is not None:
                                _payload['structured_result'] = _structured
                            if evt_type == 'cancelled':
                                _payload['cause'] = 'stop'
                            yield f"data: {json.dumps(_payload)}\n\n"
                            return
                conv_id = rows[0][4] if rows else ""
                if rows and int(rows[0][2] or 0) == GEN_STATUS_STOPPED:
                    yield f"data: {json.dumps({'type': 'cancelled', 'text': '', 'cause': 'stop', 'conversation_id': conv_id, 'task_id': task_id})}\n\n"
                    return
                if _t.time() - last_heartbeat >= _hb_interval:
                    yield f"data: {json.dumps({'type': '思考中', 'text': '仍在处理，请稍候…'})}\n\n"
                    last_heartbeat = _t.time()
                await asyncio.sleep(2)
            yield f"data: {json.dumps({'type': 'error', 'text': f'查询超时（{timeout_s}s），请重试', 'conversation_id': conv_id, 'task_id': task_id})}\n\n"

        return StreamingResponse(
            _poll_db_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive",
                     "X-Accel-Buffering": "no"},
        )

    async def event_stream():
        import time as _t
        from src.kernel.config import get_chat_stream_timeout, CHAT_STREAM_HEARTBEAT_INTERVAL as _hb_interval
        timeout_s = get_chat_stream_timeout()
        deadline = _t.time() + timeout_s
        if not task.events:
            yield f"data: {json.dumps({'type': '思考中', 'text': ''})}\n\n"
        while True:
            remaining = deadline - _t.time()
            if remaining <= 0:
                yield f"data: {json.dumps({'type': 'error', 'text': f'超时（{timeout_s}s 无输出）'})}\n\n"
                ChatTaskManager.unsubscribe(task_id, q)
                return
            try:
                item = await asyncio.wait_for(q.get(), timeout=max(min(_hb_interval, remaining), 0.1))
            except asyncio.TimeoutError:
                yield f"data: {json.dumps({'type': '思考中', 'text': '仍在处理，请稍候…'})}\n\n"
                continue
            if item is None:
                break
            yield f"data: {item}\n\n"
        final_text = task.final_text if task else ""
        if not (task and task.status == "cancelled"):
            _done_payload = _chat_done_payload(final_text)
            _task_structured = getattr(task, "structured_result", None) if task else None
            if _task_structured is not None:
                _done_payload["structured_result"] = _task_structured
            yield f"data: {json.dumps({'type': 'done', **_done_payload, 'task_id': task_id})}\n\n"
        ChatTaskManager.unsubscribe(task_id, q)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive",
                 "X-Accel-Buffering": "no"},
    )

import threading as _threading

_chat_tasks: dict = {}

_chat_tasks_lock = _threading.Lock()

_CHAT_TASK_TTL = 30 * 60


@router.post("/send/async", operation_id="chat_send_async", summary="Send message (async)", description="Async message send: DB/engine work runs in executors. Local engines return a fallback stream; remote engines return task_id.")
@audited
async def send_message_async(body: ChatMessage, user: dict = Depends(require_no_session_token)):
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(None, _sync_send_async, body, user)
    if result.get("_enqueue_task_id"):
        asyncio.ensure_future(_poll_worker(result["task_id"], result["_enqueue_task_id"],
                                           result["conversation_id"], result.get("plugins") or []))
    result.pop("_enqueue_task_id", None)
    return result

def _sync_send_async(body: ChatMessage, user: dict) -> dict:
    import time as _t, uuid as _uuid
    conv_id = body.conversation_id
    if conv_id:
        conv = _require_live_conversation(conv_id, user)
    else:
        conv_id = _create_conversation_or_http_error(user["id"], body.repo_key)
    conv = get_conversation(conv_id)
    _auto_title(conv, body.message)

    chat_task_id = "chat_" + _uuid.uuid4().hex[:12]

    cfg = _get_chat_config(user["id"])
    backend_name = cfg.get("backend", "")
    skill_name = cfg.get("skill", "") or "chat"
    skill_id = cfg.get("skill_id", 0) or 0
    repo_key = conv.get("repo_key", "") if conv else body.repo_key

    _plugins = _resolve_effective_plugins(body.plugins, cfg)
    _validate_plugins(_plugins, repo_key)

    _dispatch = _resolve_chat_dispatch_target(cfg, user, repo_key)
    if _dispatch.rejected:
        _reply = _dispatch.error
        add_message(conv_id, "agent", _reply, task_id=chat_task_id,
                    generate_status=3, plugins=_plugins)
        return _dispatch_rejection_receipt(_dispatch, conv_id, task_id="",
                                           reply=True, error_field=True)

    add_message(conv_id, "user", body.message + _build_image_markers(_save_chat_images(body.image_data, conv_id)) + _build_file_markers(_save_chat_files(body.file_data, conv_id)), task_id=chat_task_id, generate_status=1)
    mark_task_processing_by_conversation(conv_id)

    acc = _get_acc(user["username"]) or {}
    history = get_messages(conv_id, limit=20)
    from src.api.deps import get_user_token_for_repo
    user_token = get_user_token_for_repo(repo_key, user["username"], user_id=user["id"])
    gitcode_token = _resolve_gitcode_token(user_token, repo_key)

    prompt, runtime_session_id = _build_chat_prompt_for(cfg, user, acc, history, repo_key, conv, body.message,
                                                        skill_name, skill_id, backend_name=backend_name,
                                                        plugins=_plugins)

    if body.image_data:
        prompt += "\n\n" + _understand_image(body.image_data)

    if body.file_data:
        prompt += "\n\n" + _understand_files(body.file_data)

    if body.video_data:
        prompt += "\n\n" + _understand_video(body.video_data)

    from src.domains.runtime.engine.service import EXEC_MODE_DIRECT, runtime_credential_id
    rid = int(_dispatch.runtime_id or 0)
    cid = runtime_credential_id(rid)
    kind = _dispatch.kind or ""
    if _chat_local_direct_blocked(rid, cid):
        _raise_local_direct_disabled()

    if kind == EXEC_MODE_DIRECT:
        return {"task_id": "", "conversation_id": conv_id, "status": "fallback_stream",
                "_enqueue_task_id": ""}

    task_id = "chat_" + _uuid.uuid4().hex[:12]
    try:
        from src.domains.runtime.engine.service import enqueue_task
        from src.domains.runtime.engine.engine_select import single_engine_pool_fields
        from src.api.session_store import get_or_create_agent_session
        session = get_or_create_agent_session(f"chat:{user['id']}", "chat", backend_name, runtime_id=rid)
        tid = enqueue_task(
            agent_session_id=session.get("id") or "",
            runtime_id=rid,
            event_seq=None, issue_id=conversation_issue_id(conv),
            repo_key=repo_key or f"chat:{user['id']}", agent_type="chat",
            skill=skill_name or "chat",
            skill_id=skill_id,
            prompt=prompt, cwd=_get_chat_cwd(user["id"], repo_key, conv_id),
            runtime_session_id=runtime_session_id,
            event_type="chat",
            account=user.get("username") or "", user_id=user["id"],
            repo_gitcode_token="",
            **single_engine_pool_fields(rid),
            env_extra={**chat_session_env_extra(
                          user["id"], conv_id, repo_key, runtime_id=rid,
                          issue_number=(conv or {}).get("issue_number") or ""),
                       **resolve_task_server_env(rid)},
        )
        if not tid:
            _err = _enqueue_failure_text()
            _record_enqueue_failure(conv_id, _err, task_id=task_id, plugins=_plugins,
                                    log_ctx="Chat send/async enqueue empty tid")
            return _failure_receipt(_err, "CHAT_ENQUEUE_EMPTY", conv_id,
                                    task_id="", error_field=True, message_field=True)
        with _chat_tasks_lock:
            _chat_tasks[task_id] = {
                "status": "running", "events": [], "result": "", "error": "",
                "conv_id": conv_id, "user_id": user["id"],
                "created_at": _t.time(), "finished_at": 0,
                "enqueue_task_id": tid,
            }
        return {"task_id": task_id, "conversation_id": conv_id, "status": "running",
                "_enqueue_task_id": tid, "plugins": _plugins}
    except Exception as e:
        _err = _enqueue_failure_text(e)
        _record_enqueue_failure(conv_id, _err, task_id=task_id, plugins=_plugins,
                                log_ctx="Chat send/async enqueue failed")
        return _failure_receipt(_err, "CHAT_ENQUEUE_FAILED", conv_id,
                                task_id="", error_field=True, message_field=True)

async def _poll_worker(chat_task_id: str, enqueue_task_id: str, conv_id: str, plugins=None):
    _capture_chat_main_loop()
    import time as _t
    while True:
        await asyncio.sleep(2)
        from src.domains.runtime.engine.service import get_task
        tk = get_task(enqueue_task_id)
        if tk and tk.get("status") in ("completed", "failed", "cancelled"):
            final_text = tk.get("result_text") or ""
            if not final_text and tk.get("status") == "completed":
                final_text = _EMPTY_RESULT_TEXT
            elif tk.get("status") == "failed":
                final_text = _format_chat_failure_text(enqueue_task_id)
            display, structured = _normalize_chat_result(final_text)
            _add_agent_message(conv_id, final_text, plugins=plugins)
            touch_conversation(conv_id)
            with _chat_tasks_lock:
                t = _chat_tasks.get(chat_task_id)
                if t:
                    t["status"] = "done"
                    t["result"] = display
                    if structured is not None:
                        t["structured_result"] = structured
                    t["finished_at"] = _t.time()
            break

def _execute_chat_task(task_id: str):
    import asyncio as _aio
    with _chat_tasks_lock:
        task = _chat_tasks.get(task_id)
        if not task:
            return
        task["status"] = "running"

    try:
        backend_name = task.get("backend", "")
        rid = task.get("runtime_id", 0)
        prompt = task.get("prompt", "")
        conv_id = task.get("conv_id", "")
        conv = task.get("conv", {})
        user = task.get("user", {})
        skill_name = task.get("skill_name", "chat")
        skill_id = task.get("skill_id", 0)
        repo_key = task.get("repo_key", "")
        runtime_session_id = task.get("runtime_session_id", "")
        cwd = task.get("cwd", "")
        plugins = task.get("plugins") or []

        from src.domains.runtime.engine.service import (
            runtime_execution_kind, runtime_credential_id, EXEC_MODE_DIRECT,
        )
        cid = runtime_credential_id(rid)
        kind = runtime_execution_kind(rid, credential_id=cid)
        _exec_error = ""
        if _chat_local_direct_blocked(rid, cid):
            _raise_local_direct_disabled()
        if kind == EXEC_MODE_DIRECT:
            _priv_target = _chat_private_repo_reject(
                backend_name, repo_key, user, rid, kind, conversation_issue_id(conv))
            if _priv_target is not None:
                with _chat_tasks_lock:
                    t = _chat_tasks.get(task_id)
                    if t:
                        t["status"] = "error"
                        t["error"] = _priv_target.error
                        t["finished_at"] = time.time()
                return
            from src.domains.runtime.engine.executor import stream_agent
            final_text = ""
            try:
                for evt_type, data in stream_agent(
                    rid, prompt, cwd=cwd,
                    skill=skill_name, skill_id=skill_id,
                    runtime_session_id=runtime_session_id,
                    repo_gitcode_token="",
                    repo_key=repo_key,
                ):
                    if evt_type == "text" or evt_type == "token":
                        text = data if isinstance(data, str) else str(data)
                        final_text += text
                        with _chat_tasks_lock:
                            t = _chat_tasks.get(task_id)
                            if t:
                                t["events"].append({"type": "token", "data": text})
                                t["result"] = final_text
                    elif evt_type == "done" or evt_type == "complete":
                        if isinstance(data, dict):
                            _exec_errors = data.get("errors") or []
                            _exec_stderr = data.get("stderr") or ""
                            if _exec_errors:
                                _exec_error = " ".join(str(e) for e in _exec_errors) + " " + str(_exec_stderr)
                            elif _exec_stderr:
                                _exec_error = str(_exec_stderr)
                        if data:
                            final_text = data if isinstance(data, str) else (data.get("text", "") if isinstance(data, dict) else str(data))
                        break
                    elif evt_type == "error":
                        _exec_error = str(data)[:500]
                        with _chat_tasks_lock:
                            t = _chat_tasks.get(task_id)
                            if t:
                                t["error"] = str(data)[:500]
                        break
            except Exception as e:
                final_text = f"查询异常: {e}"
                with _chat_tasks_lock:
                    t = _chat_tasks.get(task_id)
                    if t:
                        t["error"] = str(e)[:500]
        else:
            from src.domains.runtime.engine.service import enqueue_task
            from src.domains.runtime.engine.engine_select import single_engine_pool_fields
            from src.api.session_store import get_or_create_agent_session
            session = get_or_create_agent_session(f"chat:{user.get('id', 0)}", "chat", backend_name, runtime_id=rid)
            tid = enqueue_task(
                agent_session_id=session.get("id") or "",
                runtime_id=rid,
                event_seq=None, issue_id=conversation_issue_id(conv),
                repo_key=repo_key or f"chat:{user.get('id', 0)}", agent_type="chat",
                skill=skill_name or "chat",
                skill_id=skill_id,
                prompt=prompt, cwd=cwd,
                runtime_session_id=runtime_session_id,
                event_type="chat",
                account=user.get("username") or "", user_id=user.get("id", 0),
                repo_gitcode_token="",
                **single_engine_pool_fields(rid),
                env_extra={**chat_session_env_extra(
                              user.get("id", 0), conv_id, repo_key, runtime_id=rid,
                              issue_number=(conv or {}).get("issue_number") or ""),
                           **resolve_task_server_env(rid)},
            )
            import time as _t
            while True:
                from src.domains.runtime.engine.service import get_task
                tk = get_task(tid)
                if tk and tk.get("status") in ("completed", "failed", "cancelled"):
                    final_text = tk.get("result_text") or ""
                    if not final_text and tk.get("status") == "completed":
                        final_text = _EMPTY_RESULT_TEXT
                    elif tk.get("status") == "failed":
                        final_text = _format_chat_failure_text(tid)
                    break
                _t.sleep(1)

        if not final_text:
            final_text = f"收到您的消息：「{task.get('body_message', '')}」\n\n当前使用 {backend_name} 后端处理。"

        _task_repo_key = task.get("repo_key", "")
        if _task_repo_key and not _task_repo_key.startswith("chat:") and _exec_error:
            _err_lower = _exec_error.lower()
            _is_401 = is_auth_401_error(_err_lower)
            if _is_401:
                try:
                    from src.kernel.token_service import detect_and_mark_repo_token_expired
                    _task_error_code = detect_and_mark_repo_token_expired(_task_repo_key) or ""
                    if _task_error_code:
                        from src.domains.runtime.vcs.platform_card import display_name_for_repo_key as _dn
                        _pName = _dn(_task_repo_key)
                        final_text = f"⚠️ {_pName} Token 已过期或被撤销，请在设置页重新绑定 Token 后重试。"
                except Exception as _te:
                    from src.kernel.config import log as _cte_log
                    _cte_log.warning(f"Chat task post-exec 401 detect failed: {_te}")

        display, structured = _normalize_chat_result(final_text)
        _add_agent_message(conv_id, final_text, plugins=plugins)
        touch_conversation(conv_id)
        try:
            _dispatch_push_to_main_loop(_push_reply_to_feishu(conv, user, final_text))
        except Exception:
            pass
        if runtime_session_id and not task.get("runtime_session_id"):
            update_conversation(conv_id, runtime_session_id=runtime_session_id)

        with _chat_tasks_lock:
            t = _chat_tasks.get(task_id)
            if t:
                t["status"] = "done"
                t["result"] = display
                if structured is not None:
                    t["structured_result"] = structured
                t["finished_at"] = _t.time()
                t["events"].append({"type": "done", "data": display})
    except Exception as e:
        import time as _t
        with _chat_tasks_lock:
            t = _chat_tasks.get(task_id)
            if t:
                t["status"] = "error"
                t["error"] = str(e)[:500]
                t["finished_at"] = _t.time()
        from src.kernel.config import log
        log.warning(f"Chat task {task_id} failed: {e}")

@router.get("/task/{task_id}/status", operation_id="chat_task_status", summary="Async task status", description="Queries chat task status (cross-machine; memory -> legacy cache -> DB fallback).")
def chat_task_status(task_id: str, user: dict = Depends(require_no_session_token)):
    import time as _t

    from src.api.chat_task_manager import ChatTaskManager
    mem = ChatTaskManager.get_status(task_id)
    if mem:
        return {
            "task_id": task_id,
            "status": mem["status"],
            "result": mem["text"],
            "text": mem["text"],
            "structured_result": mem.get("structured_result"),
            "error": mem["error"],
            "source": "memory_v2",
        }

    with _chat_tasks_lock:
        task = _chat_tasks.get(task_id)
        if task:
            return {
                "task_id": task_id,
                "status": task["status"],
                "result": task.get("result", ""),
                "text": task.get("result", ""),
                "error": task.get("error", ""),
                "conversation_id": task.get("conv_id", ""),
                "structured_result": task.get("structured_result"),
                "elapsed_ms": int(_t.time() * 1000 - task.get("created_at", 0) * 1000),
                "source": "memory_v1",
            }

    try:
        rows = [tuple(r) for r in _rt.read_all_any("messages_by_task", (task_id,))]
    except Exception as _e:
        log.warning(f"chat task status db fallback failed ({task_id}): {_e}")
        rows = []
    has_user = any(r[1] == "user" for r in rows)
    has_assistant = any(r[1] in _AGENT_ROLES for r in rows)
    if has_assistant:
        for r in rows:
            if r[1] in _AGENT_ROLES:
                content = r[3] or ""
                conv_id = r[4] or ""
                status, err = _status_from_generate_status(r[2])
                _structured = _parse_structured_column(r[6] if len(r) > 6 else None)
                return {"task_id": task_id, "status": status, "result": content,
                        "text": content,
                        "structured_result": _structured,
                        "conversation_id": conv_id, "error": err,
                        "source": "db"}
    if has_user and not has_assistant:
        if int(rows[0][2] or 0) == GEN_STATUS_STOPPED:
            return {"task_id": task_id, "status": "cancelled", "result": "",
                    "text": "", "conversation_id": rows[0][4] or "", "error": "",
                    "source": "db"}
        conv_id = (rows[0][4] if rows and len(rows[0]) > 4 else "") or ""
        age = _turn_age_secs(rows[0][5] if rows and len(rows[0]) > 5 else "")
        _orphan_timeout = _orphan_timeout_secs()
        if age is not None and age > _orphan_timeout:
            log.info(f"chat task status: orphan turn {task_id} aged {int(age)}s "
                     f"→ error (no agent row)")
            return {"task_id": task_id, "status": "error", "result": "",
                    "text": "", "conversation_id": conv_id,
                    "error": f"任务已中断（超过 {int(_orphan_timeout // 60)} 分钟无回复记录）",
                    "source": "db"}
        return {"task_id": task_id, "status": "running", "result": "",
                "text": "",
                "conversation_id": conv_id, "error": "",
                "source": "db"}
    return {"task_id": task_id, "status": "not_found"}

import json, asyncio, hashlib, tempfile, os, threading, time

from src.api.chat_session_env import chat_session_env_extra

def _safe_im_app_ref(app_id: str, provider: str = "") -> str:
    value = str(app_id or "")
    prov = str(provider or "").strip().lower()
    if prov == "slack" or value.startswith(("xoxb-", "xapp-")):
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
        return f"slack:{digest}"
    if prov == "telegram" or _looks_like_telegram_token(value):
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
        return f"telegram:{digest}"
    if prov == "wechat":
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
        return f"wechat:{digest}"
    return value[:30]

def _looks_like_telegram_token(value: str) -> bool:
    head, sep, tail = str(value or "").partition(":")
    return bool(sep and head.isdigit() and len(tail) >= 10)

def _capture_chat_main_loop() -> None:
    global _CHAT_MAIN_LOOP
    try:
        import asyncio
        loop = asyncio.get_running_loop()
        if _CHAT_MAIN_LOOP is not loop:
            _CHAT_MAIN_LOOP = loop
    except RuntimeError:
        pass

def _feishu_push_ctx(app_id: str, app_secret: str):
    ctx = _feishu_push_ctx_cache.get(app_id)
    if ctx is None:
        from src.domains.runtime.im.feishu_async import BotContext
        ctx = BotContext(app_id=app_id, app_secret=app_secret, bot_type="chat_bot")
        _feishu_push_ctx_cache[app_id] = ctx
    return ctx

def _active_im_installation(user_id):
    try:
        from src.domains.runtime.im.engine_wiring import get_active_installation
        return get_active_installation("user", owner_user_id=str(user_id)) or {}
    except Exception as e:
        log.warning(f"Chat IM: read installation failed: {e}")
        return {}

def _get_provider_installation(user_id, channel_type: str) -> dict:
    try:
        from src.domains.runtime.im.engine_wiring import get_active_installation
        return get_active_installation("user", owner_user_id=str(user_id),
                                       channel_type=str(channel_type or "")) or {}
    except Exception as e:
        log.warning(f"Chat IM: read installation({channel_type}) failed: {e}")
        return {}

def _user_im_installations(user_id) -> dict:
    out: dict = {}
    try:
        rows = mgmt_public.installation_user_channel_rows_any(str(user_id))
        for ctype, st, raw in rows or []:
            key = str(ctype or "").strip().lower()
            if not key or key in out:
                continue
            try:
                cfg = json.loads(raw or "{}")
            except Exception:
                cfg = {}
            out[key] = {"status": str(st or ""), "config": cfg if isinstance(cfg, dict) else {}}
    except Exception as e:
        log.warning(f"Chat IM: read user installations failed: {e}")
    return out

@router.post("/im/wechat/login/start", operation_id="chat_wechat_login_start",
             summary="Start WeChat ilink QR login",
             description="Requests an ilink bot QR code and returns login_id + qrcode_img_content; poll status until confirmed.")
@audited
async def chat_wechat_login_start(user: dict = Depends(require_no_session_token)):
    from src.domains.runtime.im.adapters.wechat.login import default_login_manager
    manager = default_login_manager()
    try:
        return await manager.start()
    except Exception as e:
        log.warning(f"Chat IM: wechat login start failed: {e}")
        raise HTTPException(status_code=502, detail={"code": 502, "message": "获取微信绑定二维码失败，请稍后重试"})

def _persist_wechat_login(user: dict, credentials: dict) -> bool:
    bot_token = str(credentials.get("bot_token") or "")
    bot_id = str(credentials.get("ilink_bot_id") or "")
    if not bot_token or not bot_id:
        return False
    baseurl = str(credentials.get("baseurl") or "")
    ilink_user_id = str(credentials.get("ilink_user_id") or "")
    from datetime import datetime as _dt
    extra = {
        "bot_token": bot_token,
        "ilink_user_id": ilink_user_id,
        "bound_at": _dt.now().isoformat(),
    }
    if baseurl:
        extra["baseurl"] = baseurl
    try:
        from src.domains.runtime.im.engine_wiring import (
            supersede_prior_wechat_installs,
            sync_installation,
        )
        ok = sync_installation(
            "user", owner_user_id=str(user["id"]), app_id=bot_id,
            app_secret=bot_token, channel_type="wechat", extra_config=extra)
        if ok:
            try:
                supersede_prior_wechat_installs(str(user["id"]), bot_id, ilink_user_id)
            except Exception as _se:
                log.warning(f"Chat IM: wechat supersede prior installs failed: {_se}")
        if not ok:
            log.warning("Chat IM: wechat login installation write returned false")
            return False
    except Exception as e:
        log.warning(f"Chat IM: wechat login installation write failed: {e}")
        return False
    log.info(f"Chat IM: wechat bound app_id={_safe_im_app_ref(bot_id, 'wechat')} user={user['id']}")
    try:
        from src.domains.mgmt.public import log_audit as auth_audit
        auth_audit(
            "im_installation_change",
            user_id=int(user["id"]), operator_id=int(user["id"]),
            detail={"action": "wechat_qr_bind", "provider": "wechat",
                    "app_ref": _safe_im_app_ref(bot_id, "wechat"), "scope": "user"},
        )
    except Exception as _ae:
        log.warning(f"Chat IM: wechat bind audit failed: {_ae}")
    return True

@router.get("/im/wechat/login/status", operation_id="chat_wechat_login_status",
            summary="Get WeChat ilink login status",
            description="Short-poll proxy for ilink qrcode status: wait|scaned|need_verifycode|confirmed|expired. On confirmed the credential is stored to grape_t_channel_installation.")
async def chat_wechat_login_status(id: str = Query(""), verify_code: str = Query(""),
                                   user: dict = Depends(require_no_session_token)):
    from src.domains.runtime.im.adapters.wechat.login import default_login_manager
    manager = default_login_manager()
    session = manager.get(id)
    if session is None:
        return {"status": "expired", "message": "登录会话不存在或已过期"}
    try:
        result = await manager.status(id, verify_code=verify_code)
    except Exception as e:
        log.warning(f"Chat IM: wechat login status failed: {e}")
        raise HTTPException(status_code=502, detail={"code": 502, "message": "查询扫码状态失败，请稍后重试"})
    credentials = result.pop("credentials", None)
    if result.get("status") == "confirmed" and isinstance(credentials, dict):
        if not credentials.get("_bound"):
            if _persist_wechat_login(user, credentials):
                credentials["_bound"] = True
    result.pop("_bound", None)
    return result

_IM_PROVIDERS = ("feishu", "dingtalk", "wecom", "slack", "telegram", "wechat")

_CHAT_MAIN_LOOP = None

_feishu_push_ctx_cache: dict = {}
