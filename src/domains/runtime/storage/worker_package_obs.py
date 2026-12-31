from __future__ import annotations

import hashlib
import json
import os
import posixpath
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass

from src.kernel.config import log
from src.kernel import obs_metrics
from src.kernel import worker_package_metrics
from src.domains.runtime.storage import classify_storage_status, sanitize_error_text

SOURCE_ENV = "GRAPE_WORKER_PACKAGE_SOURCE"
SOURCE_LOCAL = "local"
SOURCE_OBS = "obs"

ENDPOINT_ENV = "GRAPE_WORKER_PACKAGE_OBS_ENDPOINT"
BUCKET_ENV = "GRAPE_WORKER_PACKAGE_OBS_BUCKET"
PREFIX_ENV = "GRAPE_WORKER_PACKAGE_OBS_PREFIX"
ACCESS_KEY_ENV = "GRAPE_WORKER_PACKAGE_OBS_ACCESS_KEY"
SECRET_KEY_ENV = "GRAPE_WORKER_PACKAGE_OBS_SECRET_KEY"
PUBLISH_ACCESS_KEY_ENV = "GRAPE_WORKER_PACKAGE_OBS_PUBLISH_ACCESS_KEY"
PUBLISH_SECRET_KEY_ENV = "GRAPE_WORKER_PACKAGE_OBS_PUBLISH_SECRET_KEY"
URL_EXPIRES_ENV = "GRAPE_WORKER_PACKAGE_OBS_URL_EXPIRES"
CACHE_TTL_ENV = "GRAPE_WORKER_PACKAGE_OBS_CACHE_TTL"
LKG_PATH_ENV = "GRAPE_WORKER_PACKAGE_OBS_LKG_PATH"
PROXY_FALLBACK_ENV = "GRAPE_WORKER_PACKAGE_OBS_PROXY_FALLBACK"
ALERTS_ENABLED_ENV = "GRAPE_WORKER_PACKAGE_ALERTS_ENABLED"

DEFAULT_PREFIX = "worker-package"
DEFAULT_URL_EXPIRES = 3600
DEFAULT_CACHE_TTL = 45.0
FAILURE_CACHE_TTL = 5.0
MANIFEST_OBJECT = "current.json"

REASON_MANIFEST_MISSING = "manifest_missing"
REASON_OBJECT_MISSING = "object_missing"
REASON_OBS_UNAVAILABLE = "obs_unavailable"

_MISSING_CODES = {"NoSuchKey", "NoSuchBucket", "NoSuchObject"}

_ALERT_503_MIN_COUNT = 5
_ALERT_503_MIN_RATIO = 0.5
_ALERT_INTERVAL_SECONDS = 300.0


class WorkerPackageConfigError(RuntimeError):
    pass


class WorkerPackageUnavailable(RuntimeError):
    def __init__(self, reason: str, message: str = ""):
        super().__init__(message or reason)
        self.reason = reason
        self.message = message or reason


@dataclass(frozen=True)
class WorkerPackageObsConfig:
    endpoint: str
    bucket: str
    prefix: str
    access_key: str
    secret_key: str
    url_expires: int
    cache_ttl: float
    lkg_path: str


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def package_source() -> str:
    raw = _env(SOURCE_ENV).lower() or SOURCE_LOCAL
    if raw not in (SOURCE_LOCAL, SOURCE_OBS):
        raise WorkerPackageConfigError(f"{SOURCE_ENV} 只支持 local|obs，当前值非法")
    return raw


def is_obs_source() -> bool:
    return package_source() == SOURCE_OBS


def _default_lkg_path() -> str:
    configured = _env(LKG_PATH_ENV)
    if configured:
        return configured
    try:
        from src.kernel import worker_package as wp
        return os.path.join(wp.CACHE_DIR, "worker-package-current.json")
    except Exception:
        return os.path.join(os.getcwd(), ".worker-package-current.json")


def _positive_int(name: str, default: int, minimum: int) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        log.warning(f"worker_package_obs: {name} 非整数，使用默认值")
        return default
    if value < minimum:
        log.warning(f"worker_package_obs: {name} 小于 {minimum}，使用默认值")
        return default
    return value


def _positive_float(name: str, default: float, minimum: float) -> float:
    raw = _env(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        log.warning(f"worker_package_obs: {name} 非数值，使用默认值")
        return default
    if value < minimum:
        log.warning(f"worker_package_obs: {name} 小于 {minimum}，使用默认值")
        return default
    return value


def load_config(*, role: str = "runtime") -> WorkerPackageObsConfig:
    endpoint = _env(ENDPOINT_ENV)
    bucket = _env(BUCKET_ENV)
    prefix = _env(PREFIX_ENV).strip("/") or DEFAULT_PREFIX
    if role == "publish":
        access_key = _env(PUBLISH_ACCESS_KEY_ENV)
        secret_key = _env(PUBLISH_SECRET_KEY_ENV)
        key_envs = (PUBLISH_ACCESS_KEY_ENV, PUBLISH_SECRET_KEY_ENV)
    else:
        access_key = _env(ACCESS_KEY_ENV)
        secret_key = _env(SECRET_KEY_ENV)
        key_envs = (ACCESS_KEY_ENV, SECRET_KEY_ENV)
    missing: list[str] = []
    if not endpoint:
        missing.append(ENDPOINT_ENV)
    if not bucket:
        missing.append(BUCKET_ENV)
    if not access_key:
        missing.append(key_envs[0])
    if not secret_key:
        missing.append(key_envs[1])
    if missing:
        raise WorkerPackageConfigError(
            "worker 包 OBS 配置缺失: " + ", ".join(missing))
    return WorkerPackageObsConfig(
        endpoint=endpoint,
        bucket=bucket,
        prefix=prefix,
        access_key=access_key,
        secret_key=secret_key,
        url_expires=_positive_int(URL_EXPIRES_ENV, DEFAULT_URL_EXPIRES, 60),
        cache_ttl=_positive_float(CACHE_TTL_ENV, DEFAULT_CACHE_TTL, 1.0),
        lkg_path=_default_lkg_path(),
    )


def validate_startup_config() -> WorkerPackageObsConfig | None:
    source = package_source()
    if source != SOURCE_OBS:
        return None
    cfg = load_config(role="runtime")
    try:
        import importlib
        importlib.import_module("obs")
    except Exception as exc:
        raise WorkerPackageConfigError(
            f"esdk-obs-python 未安装，无法启用 obs 来源: {exc}") from exc
    return cfg


def proxy_fallback_enabled() -> bool:
    return _env(PROXY_FALLBACK_ENV).lower() in ("1", "true", "yes", "on")


def alerts_enabled() -> bool:
    return _env(ALERTS_ENABLED_ENV).lower() in ("1", "true", "yes", "on")


def _full_key(cfg: WorkerPackageObsConfig, key: str) -> str:
    rel = (key or "").lstrip("/")
    if cfg.prefix and (rel == cfg.prefix or rel.startswith(cfg.prefix + "/")):
        return rel
    return f"{cfg.prefix}/{rel}" if cfg.prefix else rel


def manifest_pointer_key(cfg: WorkerPackageObsConfig) -> str:
    return _full_key(cfg, MANIFEST_OBJECT)


def version_object_key(cfg: WorkerPackageObsConfig, version: str) -> str:
    ver = (version or "").strip().strip("/")
    return _full_key(cfg, f"{ver}/grape-worker-linux-{ver}.tar.gz")


def _validate_object_key(cfg: WorkerPackageObsConfig, key: str) -> str:
    raw = (key or "").strip()
    if not raw:
        raise WorkerPackageUnavailable(REASON_OBJECT_MISSING, "release manifest key missing")
    full = _full_key(cfg, raw)
    normalized = posixpath.normpath(full)
    if normalized != full or ".." in full.split("/"):
        raise WorkerPackageUnavailable(REASON_OBJECT_MISSING, "release manifest key invalid")
    if cfg.prefix and not full.startswith(cfg.prefix + "/"):
        raise WorkerPackageUnavailable(REASON_OBJECT_MISSING, "release manifest key outside prefix")
    return full


def _field(resp, name: str):
    if resp is None:
        return None
    if isinstance(resp, dict):
        value = resp.get(name)
    else:
        try:
            value = getattr(resp, name, None)
        except Exception:
            value = None
        if value is None:
            try:
                value = resp.get(name)
            except Exception:
                value = None
    return value


def _resp_status(resp) -> int:
    try:
        return int(_field(resp, "status") or 0)
    except (TypeError, ValueError):
        return 0


def _resp_error_code(resp) -> str:
    return str(_field(resp, "errorCode") or "")


def _resp_body_bytes(resp) -> bytes | None:
    body = _field(resp, "body")
    if isinstance(body, (bytes, bytearray)):
        return bytes(body)
    if isinstance(body, dict):
        buf = body.get("buffer")
        if isinstance(buf, (bytes, bytearray)):
            return bytes(buf)
    return None


def _is_missing_resp(resp) -> bool:
    return _resp_status(resp) == 404 or _resp_error_code(resp) in _MISSING_CODES


def _client_factory(cfg: WorkerPackageObsConfig):
    try:
        from obs import ObsClient
    except Exception as exc:
        raise WorkerPackageConfigError(
            f"esdk-obs-python 未安装，无法访问 worker 包 OBS: {exc}") from exc
    return ObsClient(access_key_id=cfg.access_key,
                     secret_access_key=cfg.secret_key,
                     server=cfg.endpoint)


_clients_lock = threading.Lock()
_clients: dict = {}


def make_client(cfg: WorkerPackageObsConfig):
    cache_key = (cfg.endpoint, cfg.bucket, cfg.access_key, cfg.secret_key)
    with _clients_lock:
        client = _clients.get(cache_key)
        if client is None:
            client = _client_factory(cfg)
            _clients[cache_key] = client
        return client


def reset_clients() -> None:
    with _clients_lock:
        _clients.clear()


def _exc_missing(exc) -> bool:
    if getattr(exc, "status", None) == 404:
        return True
    return str(getattr(exc, "errorCode", "") or "") in _MISSING_CODES


def _exc_status(exc) -> int:
    try:
        return int(getattr(exc, "status", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _exc_error_code(exc) -> str:
    return str(getattr(exc, "errorCode", "") or "")


def _exc_request_id(exc) -> str:
    return str(getattr(exc, "requestId", "") or getattr(exc, "request_id", "") or "")


def _resp_request_id(resp) -> str:
    rid = _field(resp, "requestId")
    if rid:
        return str(rid)
    try:
        header = getattr(resp, "header", None) or []
        for key, value in header:
            if str(key).strip().lower() == "x-obs-request-id" and value:
                return str(value)
    except Exception:
        pass
    return ""


@contextmanager
def _op_timer(op: str):
    started = time.monotonic()
    try:
        yield
    finally:
        try:
            obs_metrics.observe_duration(op, time.monotonic() - started)
        except Exception:
            pass


@contextmanager
def _obs_timer(op: str, target: str, attrs: dict | None = None):
    from src.kernel.otel import external_call_span
    payload = {"obs.op": op, "obs.key": target}
    payload.update(attrs or {})
    with external_call_span("obs", f"{op} {target}", payload):
        with _op_timer(op):
            yield


def _observe_success(op: str, key: str, *, status: int, request_id: str,
                     elapsed: float, extra: str = "") -> None:
    suffix = f" {extra}" if extra else ""
    log.info(
        f"worker_package_obs op_ok op={op} key={key} status={status or 0} "
        f"requestId={request_id or '-'} elapsed={elapsed:.3f}s{suffix}")


def _observe_failure(op: str, key: str, *, status: int, error_code: str = "",
                     request_id: str = "", message: str = "", elapsed: float = 0.0,
                     missing: bool = False) -> None:
    kind = "missing" if missing else classify_storage_status(status, error_code)
    safe = sanitize_error_text(message)
    log.warning(
        f"worker_package_obs op_failed op={op} key={key} status={status or 0} "
        f"kind={kind} errorCode={error_code or '-'} requestId={request_id or '-'} "
        f"elapsed={elapsed:.3f}s error={safe or '-'}")
    try:
        obs_metrics.observe_failure(op, status, kind)
    except Exception:
        pass


def get_object_bytes(cfg: WorkerPackageObsConfig, client, key: str):
    full = _full_key(cfg, key)
    op = "get"
    started = time.monotonic()
    with _obs_timer(op, full):
        try:
            resp = client.getObject(cfg.bucket, full, loadStreamInMemory=True)
        except Exception as exc:
            missing = _exc_missing(exc)
            _observe_failure(op, full, status=_exc_status(exc), error_code=_exc_error_code(exc),
                             request_id=_exc_request_id(exc), message=str(exc),
                             elapsed=time.monotonic() - started, missing=missing)
            if missing:
                return None, REASON_MANIFEST_MISSING
            raise WorkerPackageUnavailable(
                REASON_OBS_UNAVAILABLE, f"OBS 读取异常: {exc}") from exc
        status = _resp_status(resp)
        error_code = _resp_error_code(resp)
        request_id = _resp_request_id(resp)
        elapsed = time.monotonic() - started
        if status and 200 <= status < 300:
            data = _resp_body_bytes(resp)
            if data is None:
                _observe_failure(op, full, status=status, error_code=error_code,
                                 request_id=request_id, message="OBS 返回空响应体",
                                 elapsed=elapsed)
                raise WorkerPackageUnavailable(REASON_OBS_UNAVAILABLE, "OBS 返回空响应体")
            _observe_success(op, full, status=status, request_id=request_id,
                             elapsed=elapsed, extra=f"bytes={len(data)}")
            return data, None
        if _is_missing_resp(resp):
            _observe_failure(op, full, status=status, error_code=error_code,
                             request_id=request_id, message="release manifest missing",
                             elapsed=elapsed, missing=True)
            return None, REASON_MANIFEST_MISSING
        _observe_failure(op, full, status=status, error_code=error_code,
                         request_id=request_id, message="OBS 读取失败",
                         elapsed=elapsed, missing=False)
        raise WorkerPackageUnavailable(
            REASON_OBS_UNAVAILABLE,
            f"OBS 读取失败 status={status} errorCode={error_code or '-'}")


def head_object(cfg: WorkerPackageObsConfig, client, key: str) -> bool:
    full = _full_key(cfg, key)
    op = "get"
    started = time.monotonic()
    with _obs_timer(op, full):
        try:
            resp = client.headObject(cfg.bucket, full)
        except Exception as exc:
            missing = _exc_missing(exc)
            _observe_failure(op, full, status=_exc_status(exc), error_code=_exc_error_code(exc),
                             request_id=_exc_request_id(exc), message=str(exc),
                             elapsed=time.monotonic() - started, missing=missing)
            if missing:
                raise WorkerPackageUnavailable(
                    REASON_OBJECT_MISSING, f"release object missing: {full}") from exc
            raise WorkerPackageUnavailable(
                REASON_OBS_UNAVAILABLE, f"OBS head 异常: {exc}") from exc
        status = _resp_status(resp)
        error_code = _resp_error_code(resp)
        request_id = _resp_request_id(resp)
        elapsed = time.monotonic() - started
        if status and 200 <= status < 300:
            _observe_success(op, full, status=status, request_id=request_id,
                             elapsed=elapsed, extra="method=head")
            return True
        if _is_missing_resp(resp):
            _observe_failure(op, full, status=status, error_code=error_code,
                             request_id=request_id, message=f"release object missing: {full}",
                             elapsed=elapsed, missing=True)
            raise WorkerPackageUnavailable(
                REASON_OBJECT_MISSING, f"release object missing: {full}")
        _observe_failure(op, full, status=status, error_code=error_code,
                         request_id=request_id, message="OBS head 失败",
                         elapsed=elapsed, missing=False)
        raise WorkerPackageUnavailable(
            REASON_OBS_UNAVAILABLE,
            f"OBS head 失败 status={status} errorCode={error_code or '-'}")


def put_bytes(cfg: WorkerPackageObsConfig, client, key: str, data: bytes) -> str:
    full = _full_key(cfg, key)
    op = "put"
    started = time.monotonic()
    with _obs_timer(op, full, {"obs.size": len(data)}):
        try:
            resp = client.putObject(cfg.bucket, full, data)
        except Exception as exc:
            _observe_failure(op, full, status=_exc_status(exc), error_code=_exc_error_code(exc),
                             request_id=_exc_request_id(exc), message=str(exc),
                             elapsed=time.monotonic() - started)
            raise WorkerPackageUnavailable(
                REASON_OBS_UNAVAILABLE, f"OBS 写入异常: {exc}") from exc
        status = _resp_status(resp)
        error_code = _resp_error_code(resp)
        request_id = _resp_request_id(resp)
        elapsed = time.monotonic() - started
        if status and 200 <= status < 300:
            _observe_success(op, full, status=status, request_id=request_id,
                             elapsed=elapsed, extra=f"bytes={len(data)}")
            return key
        _observe_failure(op, full, status=status, error_code=error_code,
                         request_id=request_id, message="OBS 写入失败", elapsed=elapsed)
        raise WorkerPackageUnavailable(
            REASON_OBS_UNAVAILABLE,
            f"OBS 写入失败 status={status} errorCode={error_code or '-'}")


def put_file(cfg: WorkerPackageObsConfig, client, key: str, path: str) -> str:
    full = _full_key(cfg, key)
    op = "put_file"
    started = time.monotonic()
    with _obs_timer(op, full):
        try:
            resp = client.putFile(cfg.bucket, full, path)
        except Exception as exc:
            _observe_failure(op, full, status=_exc_status(exc), error_code=_exc_error_code(exc),
                             request_id=_exc_request_id(exc), message=str(exc),
                             elapsed=time.monotonic() - started)
            raise WorkerPackageUnavailable(
                REASON_OBS_UNAVAILABLE, f"OBS 上传异常: {exc}") from exc
        status = _resp_status(resp)
        error_code = _resp_error_code(resp)
        request_id = _resp_request_id(resp)
        elapsed = time.monotonic() - started
        if status and 200 <= status < 300:
            _observe_success(op, full, status=status, request_id=request_id, elapsed=elapsed)
            return key
        _observe_failure(op, full, status=status, error_code=error_code,
                         request_id=request_id, message="OBS 上传失败", elapsed=elapsed)
        raise WorkerPackageUnavailable(
            REASON_OBS_UNAVAILABLE,
            f"OBS 上传失败 status={status} errorCode={error_code or '-'}")


def download_to_file(cfg: WorkerPackageObsConfig, client, key: str, path: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    full = _full_key(cfg, key)
    op = "get_file"
    started = time.monotonic()
    with _obs_timer(op, full):
        try:
            resp = client.getObject(cfg.bucket, full, downloadPath=path)
        except Exception as exc:
            missing = _exc_missing(exc)
            _observe_failure(op, full, status=_exc_status(exc), error_code=_exc_error_code(exc),
                             request_id=_exc_request_id(exc), message=str(exc),
                             elapsed=time.monotonic() - started, missing=missing)
            if missing:
                raise WorkerPackageUnavailable(
                    REASON_OBJECT_MISSING, f"release object missing: {full}") from exc
            raise WorkerPackageUnavailable(
                REASON_OBS_UNAVAILABLE, f"OBS 下载异常: {exc}") from exc
        status = _resp_status(resp)
        error_code = _resp_error_code(resp)
        request_id = _resp_request_id(resp)
        elapsed = time.monotonic() - started
        if status and 200 <= status < 300 and os.path.isfile(path):
            _observe_success(op, full, status=status, request_id=request_id, elapsed=elapsed)
            return
        if _is_missing_resp(resp):
            _observe_failure(op, full, status=status, error_code=error_code,
                             request_id=request_id, message=f"release object missing: {full}",
                             elapsed=elapsed, missing=True)
            raise WorkerPackageUnavailable(
                REASON_OBJECT_MISSING, f"release object missing: {full}")
        _observe_failure(op, full, status=status, error_code=error_code,
                         request_id=request_id, message="OBS 下载失败", elapsed=elapsed)
        raise WorkerPackageUnavailable(
            REASON_OBS_UNAVAILABLE,
            f"OBS 下载失败 status={status} errorCode={error_code or '-'}")


def list_objects(cfg: WorkerPackageObsConfig, client, prefix: str) -> list[dict]:
    items: list[dict] = []
    marker = None
    full_prefix = _full_key(cfg, prefix)
    op = "list"
    started = time.monotonic()
    with _obs_timer(op, full_prefix):
        while True:
            kwargs = {"prefix": full_prefix}
            if marker:
                kwargs["marker"] = marker
            try:
                resp = client.listObjects(cfg.bucket, **kwargs)
            except Exception as exc:
                _observe_failure(op, full_prefix, status=_exc_status(exc),
                                 error_code=_exc_error_code(exc),
                                 request_id=_exc_request_id(exc), message=str(exc),
                                 elapsed=time.monotonic() - started)
                raise WorkerPackageUnavailable(
                    REASON_OBS_UNAVAILABLE, f"OBS list 异常: {exc}") from exc
            status = _resp_status(resp)
            error_code = _resp_error_code(resp)
            if status and not (200 <= status < 300):
                _observe_failure(op, full_prefix, status=status, error_code=error_code,
                                 request_id=_resp_request_id(resp),
                                 message="OBS list 失败",
                                 elapsed=time.monotonic() - started,
                                 missing=_is_missing_resp(resp))
                raise WorkerPackageUnavailable(
                    REASON_OBS_UNAVAILABLE,
                    f"OBS list 失败 status={status} errorCode={error_code or '-'}")
            body = _field(resp, "body")
            if isinstance(body, dict):
                contents = body.get("contents") or []
                truncated = body.get("is_truncated") or body.get("isTruncated")
            else:
                contents = []
                truncated = False
            for content in contents:
                if isinstance(content, dict):
                    full = str(content.get("key") or "")
                    last_mod = str(content.get("lastModified") or "")
                else:
                    full = str(getattr(content, "key", "") or "")
                    last_mod = str(getattr(content, "lastModified", "") or "")
                if not full:
                    continue
                rel = full[len(cfg.prefix) + 1:] if cfg.prefix and full.startswith(cfg.prefix + "/") else full
                items.append({"key": rel, "full_key": full, "last_modified": last_mod})
            if truncated and items:
                marker = items[-1]["full_key"]
            else:
                break
    _observe_success(op, full_prefix, status=_resp_status(resp),
                     request_id=_resp_request_id(resp),
                     elapsed=time.monotonic() - started, extra=f"items={len(items)}")
    return items


def delete_object(cfg: WorkerPackageObsConfig, client, key: str) -> bool:
    full = _full_key(cfg, key)
    op = "delete"
    started = time.monotonic()
    with _obs_timer(op, full):
        try:
            resp = client.deleteObject(cfg.bucket, full)
        except Exception as exc:
            _observe_failure(op, full, status=_exc_status(exc), error_code=_exc_error_code(exc),
                             request_id=_exc_request_id(exc), message=str(exc),
                             elapsed=time.monotonic() - started, missing=_exc_missing(exc))
            return False
        status = _resp_status(resp)
        error_code = _resp_error_code(resp)
        request_id = _resp_request_id(resp)
        elapsed = time.monotonic() - started
        if not status or 200 <= status < 300:
            _observe_success(op, full, status=status, request_id=request_id, elapsed=elapsed)
            return True
        _observe_failure(op, full, status=status, error_code=error_code,
                         request_id=request_id, message="OBS 删除失败",
                         elapsed=elapsed, missing=_is_missing_resp(resp))
        return False


def delete_prefix_stats(cfg: WorkerPackageObsConfig, client, prefix: str) -> dict:
    items = list_objects(cfg, client, prefix)
    deleted = 0
    failed: list[str] = []
    for item in items:
        if delete_object(cfg, client, item["full_key"]):
            deleted += 1
        else:
            failed.append(str(item.get("key") or item.get("full_key") or ""))
    return {"total": len(items), "deleted": deleted, "failed": failed}


def delete_prefix(cfg: WorkerPackageObsConfig, client, prefix: str) -> int:
    return int(delete_prefix_stats(cfg, client, prefix)["deleted"])


def signed_get_url(cfg: WorkerPackageObsConfig, client, key: str,
                   expires: int | None = None) -> str:
    exp = int(expires or cfg.url_expires)
    full = _full_key(cfg, key)
    op = "sign"
    started = time.monotonic()
    with _obs_timer(op, full):
        try:
            resp = client.createSignedUrl("GET", cfg.bucket, full, expires=exp)
        except WorkerPackageUnavailable:
            raise
        except Exception as exc:
            _observe_failure(op, full, status=_exc_status(exc), error_code=_exc_error_code(exc),
                             request_id=_exc_request_id(exc), message=str(exc),
                             elapsed=time.monotonic() - started)
            raise WorkerPackageUnavailable(
                REASON_OBS_UNAVAILABLE, f"预签名失败: {exc}") from exc
        url = _field(resp, "signedUrl")
        if isinstance(url, dict):
            url = None
        if not url:
            _observe_failure(op, full, status=_resp_status(resp),
                             error_code=_resp_error_code(resp),
                             request_id=_resp_request_id(resp),
                             message="预签名返回空地址",
                             elapsed=time.monotonic() - started)
            raise WorkerPackageUnavailable(REASON_OBS_UNAVAILABLE, "预签名返回空地址")
        _observe_success(op, full, status=_resp_status(resp),
                         request_id=_resp_request_id(resp),
                         elapsed=time.monotonic() - started,
                         extra=f"expires={exp}")
        return str(url)


def open_object_stream(url: str, timeout: float = 60.0):
    import urllib.request
    op = "get_file"
    started = time.monotonic()
    with _obs_timer(op, "proxy-url", {"obs.mode": "proxy"}):
        try:
            resp = urllib.request.urlopen(url, timeout=timeout)
        except Exception as exc:
            _observe_failure(op, "proxy-url", status=0,
                             request_id=_exc_request_id(exc), message=str(exc),
                             elapsed=time.monotonic() - started)
            raise WorkerPackageUnavailable(
                REASON_OBS_UNAVAILABLE, f"代理拉取失败: {exc}") from exc
        _observe_success(op, "proxy-url", status=int(getattr(resp, "status", 0) or 0),
                         request_id="", elapsed=time.monotonic() - started,
                         extra="mode=proxy")
        return resp


def _normalize_version(raw: str) -> str:
    try:
        from src.kernel.worker_package import normalize_worker_version
        return normalize_worker_version(raw or "")
    except Exception:
        return str(raw or "").strip()


def _validate_manifest(raw: object) -> dict:
    if not isinstance(raw, dict):
        raise WorkerPackageUnavailable(REASON_OBS_UNAVAILABLE, "release manifest 非对象")
    variants = raw.get("variants")
    if not isinstance(variants, dict):
        raise WorkerPackageUnavailable(REASON_OBS_UNAVAILABLE, "release manifest variants 缺失")
    linux = variants.get("linux")
    if not isinstance(linux, dict):
        raise WorkerPackageUnavailable(REASON_OBS_UNAVAILABLE, "release manifest linux 变体缺失")
    if not str(linux.get("key") or "").strip():
        raise WorkerPackageUnavailable(REASON_OBJECT_MISSING, "release manifest 缺少对象 key")
    return raw


def _read_lkg(cfg: WorkerPackageObsConfig) -> dict | None:
    try:
        with open(cfg.lkg_path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception:
        return None
    if isinstance(raw, dict) and isinstance(raw.get("manifest"), dict):
        raw = raw["manifest"]
    try:
        return _validate_manifest(raw)
    except WorkerPackageUnavailable:
        return None


def _write_lkg(cfg: WorkerPackageObsConfig, manifest: dict) -> None:
    try:
        os.makedirs(os.path.dirname(cfg.lkg_path) or ".", exist_ok=True)
        tmp = f"{cfg.lkg_path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, ensure_ascii=False, sort_keys=True)
        os.replace(tmp, cfg.lkg_path)
    except Exception as exc:
        log.warning(f"worker_package_obs: 写入 last-known-good 失败: {exc}")


_cache_lock = threading.Lock()
_cache: dict = {
    "key": None,
    "manifest": None,
    "source": "",
    "ts": 0.0,
    "error_reason": "",
    "error_message": "",
    "error_ts": 0.0,
}


def reset_cache() -> None:
    with _cache_lock:
        _cache.update(key=None, manifest=None, source="", ts=0.0,
                      error_reason="", error_message="", error_ts=0.0)
    _reset_alert_baseline()


def _cache_key(cfg: WorkerPackageObsConfig) -> tuple:
    return (cfg.endpoint, cfg.bucket, cfg.prefix, cfg.lkg_path)


def _manifest_entry(cfg: WorkerPackageObsConfig, manifest: dict, source: str) -> dict:
    linux = manifest["variants"]["linux"]
    source_version = str(manifest.get("source_version") or "").strip()
    version = str(linux.get("version") or "").strip()
    normalized = str(linux.get("normalized_version") or "").strip()
    if not normalized:
        normalized = _normalize_version(source_version or version)
    return {
        "manifest": manifest,
        "source": source,
        "key": str(linux.get("key") or ""),
        "version": version,
        "normalized_version": normalized,
        "source_version": source_version,
        "size": int(linux.get("size") or 0),
        "sha256": str(linux.get("sha256") or "").strip().lower(),
    }


def fetch_manifest(cfg: WorkerPackageObsConfig, client) -> dict:
    data, error_reason = get_object_bytes(cfg, client, manifest_pointer_key(cfg))
    if error_reason or data is None:
        raise WorkerPackageUnavailable(REASON_MANIFEST_MISSING, "release manifest missing")
    try:
        raw = json.loads(data.decode("utf-8"))
    except Exception as exc:
        raise WorkerPackageUnavailable(
            REASON_OBS_UNAVAILABLE, f"release manifest 非法 JSON: {exc}") from exc
    return _validate_manifest(raw)


def get_current_release(*, force: bool = False, verify_object: bool = True) -> dict:
    cfg = load_config(role="runtime")
    key = _cache_key(cfg)
    now = time.monotonic()
    with _cache_lock:
        if not force and _cache["key"] == key:
            if _cache["manifest"] is not None and (now - _cache["ts"]) < cfg.cache_ttl:
                return _manifest_entry(cfg, _cache["manifest"], _cache["source"])
            if _cache["error_reason"] and (now - _cache["error_ts"]) < FAILURE_CACHE_TTL:
                raise WorkerPackageUnavailable(_cache["error_reason"], _cache["error_message"])
    client = make_client(cfg)
    try:
        manifest = fetch_manifest(cfg, client)
        entry = _manifest_entry(cfg, manifest, "obs")
        object_key = _validate_object_key(cfg, entry["key"])
        if verify_object:
            head_object(cfg, client, object_key)
    except WorkerPackageUnavailable as err:
        lkg = _read_lkg(cfg)
        if lkg is not None and err.reason == REASON_OBS_UNAVAILABLE:
            entry = _manifest_entry(cfg, lkg, "last_known_good")
            with _cache_lock:
                _cache.update(key=key, manifest=lkg, source="last_known_good",
                              ts=now, error_reason="", error_message="", error_ts=0.0)
            log.warning(
                f"worker_package_obs: OBS 不可用，使用 last-known-good reason={err.reason}")
            return entry
        with _cache_lock:
            _cache.update(key=key, error_reason=err.reason,
                          error_message=err.message, error_ts=now)
        raise
    with _cache_lock:
        _cache.update(key=key, manifest=manifest, source="obs", ts=now,
                      error_reason="", error_message="", error_ts=0.0)
    _write_lkg(cfg, manifest)
    return entry


def published_version_or_code(fallback_version, normalize) -> str:
    try:
        entry = get_current_release(verify_object=False)
    except WorkerPackageUnavailable as err:
        log.warning(
            f"worker_package_obs: 已发布版本读取失败 reason={err.reason}，回落本机代码版本")
        return fallback_version()
    normalized = entry["normalized_version"]
    if not normalized:
        return fallback_version()
    code_norm = normalize(fallback_version())
    if code_norm and code_norm != normalized:
        _record_code_ahead(normalized, code_norm)
    return normalized


_stats_lock = threading.Lock()
_stats: dict = {
    "302": 0,
    "proxy": 0,
    "503": {},
    "last_alert_ts": 0.0,
    "code_ahead": {},
    "code_ahead_alerts": 0,
}
_alert_baseline: dict = {"counts": None, "ts": 0.0}


def _reset_alert_baseline() -> None:
    with _stats_lock:
        _alert_baseline["counts"] = None
        _alert_baseline["ts"] = 0.0
        _stats["last_alert_ts"] = 0.0


def record_download(status: int, *, route: str = "", reason: str = "",
                    version: str = "", normalized_version: str = "",
                    sha256: str = "", size: int = 0,
                    source: str = "", key: str = "") -> None:
    with _stats_lock:
        if status == 302:
            _stats["302"] = int(_stats.get("302") or 0) + 1
        elif status == 503:
            bucket = _stats.setdefault("503", {})
            bucket[reason or "unknown"] = int(bucket.get(reason or "unknown") or 0) + 1
    log.info(
        "worker package download obs route=%s status=%s reason=%s version=%s "
        "normalized_version=%s sha256=%s size=%s source=%s key=%s",
        route, status, reason or "-", version or "-", normalized_version or "-",
        sha256 or "-", size, source or "-", key or "-")
    try:
        worker_package_metrics.record_download(status, reason or "")
    except Exception:
        pass
    _evaluate_alerts()


def record_proxy_download(*, route: str = "", version: str = "", sha256: str = "",
                          size: int = 0, source: str = "") -> None:
    with _stats_lock:
        _stats["proxy"] = int(_stats.get("proxy") or 0) + 1
    log.info(
        "worker package download obs route=%s status=200 mode=proxy version=%s "
        "sha256=%s size=%s source=%s",
        route, version or "-", sha256 or "-", size, source or "-")
    try:
        worker_package_metrics.record_proxy_download()
    except Exception:
        pass


def download_metrics_snapshot() -> dict:
    with _stats_lock:
        return {
            "status_302": int(_stats.get("302") or 0),
            "proxy": int(_stats.get("proxy") or 0),
            "status_503": dict(_stats.get("503") or {}),
            "code_ahead_alerts": int(_stats.get("code_ahead_alerts") or 0),
        }


def _record_code_ahead(published_norm: str, code_norm: str) -> None:
    now = time.monotonic()
    with _stats_lock:
        last = _stats["code_ahead"].get(code_norm) or 0.0
        if now - last < _ALERT_INTERVAL_SECONDS:
            return
        _stats["code_ahead"][code_norm] = now
        _stats["code_ahead_alerts"] = int(_stats.get("code_ahead_alerts") or 0) + 1
    log.warning(
        "worker_package_alert kind=code_ahead 代码已前进、worker 包未发布 "
        "code_version=%s published_version=%s", code_norm, published_norm)
    try:
        worker_package_metrics.record_code_ahead()
    except Exception:
        pass


def _evaluate_alerts() -> None:
    if not alerts_enabled():
        return
    with _stats_lock:
        baseline = _alert_baseline["counts"]
        current_counts = {
            "302": int(_stats.get("302") or 0),
            "proxy": int(_stats.get("proxy") or 0),
            "503": dict(_stats.get("503") or {}),
        }
        if baseline is None:
            _alert_baseline["counts"] = _alert_baseline["counts"] or current_counts
            _alert_baseline["ts"] = time.monotonic()
            return
        now = time.monotonic()
        if now - float(_stats.get("last_alert_ts") or 0.0) < _ALERT_INTERVAL_SECONDS:
            return
        fail_delta = 0
        ok_delta = 0
        for reason, count in current_counts["503"].items():
            fail_delta += max(0, int(count) - int((baseline.get("503") or {}).get(reason) or 0))
        ok_delta = max(0, current_counts["302"] - int(baseline.get("302") or 0))
        total = fail_delta + ok_delta
        if fail_delta < _ALERT_503_MIN_COUNT or total <= 0:
            return
        ratio = fail_delta / total
        if ratio < _ALERT_503_MIN_RATIO:
            return
        _stats["last_alert_ts"] = now
        _alert_baseline["counts"] = current_counts
        _alert_baseline["ts"] = now
    log.warning(
        "worker_package_alert kind=download_503 近窗口 worker 包下载 503 比例升高 "
        "fail=%s total=%s ratio=%.2f", fail_delta, total, ratio)