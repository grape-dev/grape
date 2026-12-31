from __future__ import annotations

import contextlib
import time

from src.kernel import endpoint_guard as _eg
from src.kernel import endpoint_guard_metrics as _guard_metrics
from src.kernel.config import log
from src.kernel.endpoint_guard import EndpointGuardError
from src.kernel.otel import feature_span

DEFAULT_CHUNK_BYTES = 8192


def _socket_of(obj):
    if obj is None:
        return None
    candidates = [obj, getattr(obj, "sock", None)]
    fp = getattr(obj, "fp", None)
    if fp is not None:
        candidates.extend([fp, getattr(fp, "raw", None),
                           getattr(getattr(fp, "raw", None), "_sock", None),
                           getattr(fp, "_sock", None)])
    for candidate in candidates:
        if candidate is not None and hasattr(candidate, "settimeout"):
            return candidate
    return None


def _apply_timeout(obj, timeout) -> None:
    if timeout is None:
        return
    sock = _socket_of(obj)
    if sock is None:
        return
    try:
        sock.settimeout(timeout)
    except OSError as _oe:
        log.debug(f"socket settimeout skipped: {_oe}")


class BoundedDownloadError(Exception):
    def __init__(self, outcome: str, reason: str, detail: str = ""):
        self.outcome = str(outcome)
        self.reason = str(reason)
        self.detail = str(detail)
        super().__init__(self.reason)


def _mark_span(span, outcome, reason=None):
    if span is None:
        return
    span.set_attribute("guard.outcome", outcome)
    if reason is not None:
        span.set_attribute("guard.reason", reason)


def _emit_outcome(feature, outcome, reason, span, log_prefix, level="warning", extra=""):
    _guard_metrics.record(feature, "download", outcome, reason)
    _mark_span(span, outcome, reason)
    getattr(log, level)(
        f"{log_prefix}: "
        f"{'outbound blocked' if outcome == 'blocked' else 'download ' + outcome} "
        f"feature={feature} operation=download status={reason}"
        + (f" {extra}" if extra else ""))


def _raise_outcome(feature, outcome, reason, span, log_prefix, detail="", level="warning", extra=""):
    _emit_outcome(feature, outcome, reason, span, log_prefix, level=level, extra=extra)
    raise BoundedDownloadError(outcome, reason, detail)


def _remaining_time(deadline):
    if deadline is None:
        return None
    remainder = deadline - time.monotonic()
    if remainder <= 0:
        raise TimeoutError
    return remainder


def _send_request(conn, target, user_agent, deadline):
    _apply_timeout(conn, _remaining_time(deadline))
    conn.request("GET", target.request_path, headers={
        "Host": target.netloc,
        "User-Agent": user_agent,
        "Connection": "close",
    })
    _apply_timeout(conn, _remaining_time(deadline))
    return conn.getresponse()


def _read_bounded(resp, max_bytes, chunk_bytes, deadline):
    chunks = []
    total = 0
    while True:
        _apply_timeout(resp, _remaining_time(deadline))
        chunk = resp.read(chunk_bytes)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise _TooLarge(total, max_bytes)
        chunks.append(chunk)
    return b"".join(chunks), total


class _TooLarge(Exception):
    def __init__(self, total, max_bytes):
        self.total = total
        self.max_bytes = max_bytes


def _validate_payload(data, validator):
    if validator is None:
        return None
    return validator(data)


def fetch_bounded_url(url: str, *,
                      feature: str,
                      max_bytes: int,
                      timeout: float,
                      user_agent: str,
                      log_prefix: str,
                      allowed_log: str,
                      resolve_pinned_target=None,
                      open_pinned_connection=None,
                      resolve_kwargs: dict | None = None,
                      clamp_timeout: bool = False,
                      chunk_bytes: int = DEFAULT_CHUNK_BYTES,
                      validator=None,
                      span=None):
    resolve = resolve_pinned_target or _eg.resolve_pinned_target
    open_conn = open_pinned_connection or _eg.open_pinned_connection
    resolve_kwargs = dict(resolve_kwargs or {})
    span_name = f"outbound_guard.{feature}.download"
    span_cm = (feature_span(span_name, {
        "feature": feature, "operation": "download"})
        if span is None else contextlib.nullcontext(span))

    with span_cm as active_span:
        effective_timeout = (_eg.clamp_timeout(timeout)
                             if clamp_timeout else timeout)
        deadline = None
        if effective_timeout and float(effective_timeout) > 0:
            deadline = time.monotonic() + float(effective_timeout)
        try:
            target = resolve(url, **resolve_kwargs)
            conn = open_conn(target, timeout=_remaining_time(deadline))
            try:
                resp = _send_request(conn, target, user_agent, deadline)
                if 300 <= resp.status < 400:
                    raise EndpointGuardError(
                        _eg.CODE_REDIRECT,
                        f"redirect rejected (status {resp.status})")
                if not 200 <= resp.status < 300:
                    _raise_outcome(feature, "failed", "http_status",
                                   active_span, log_prefix,
                                   extra=f"status={resp.status}")
                data = b""
                total = 0
                try:
                    data, total = _read_bounded(resp, max_bytes, chunk_bytes, deadline)
                except _TooLarge as e:
                    _raise_outcome(feature, "degraded", "too_large",
                                   active_span, log_prefix,
                                   detail=f"exceeds size limit ({e.total}>{e.max_bytes} bytes)",
                                   extra=f"bytes={e.total}")
                invalid_reason = _validate_payload(data, validator)
                if invalid_reason:
                    _raise_outcome(feature, "failed", invalid_reason,
                                   active_span, log_prefix)
                _guard_metrics.record(feature, "download", "allowed", "ok")
                _mark_span(active_span, "allowed")
                log.info(
                    f"{log_prefix}: {allowed_log} feature={feature} "
                    f"operation=download status={resp.status} bytes={total}")
                return data
            finally:
                conn.close()
        except BoundedDownloadError:
            raise
        except EndpointGuardError as e:
            _raise_outcome(feature, "blocked", e.code, active_span, log_prefix)
        except TimeoutError:
            _raise_outcome(feature, "failed", "timeout", active_span, log_prefix)
        except Exception as e:
            _emit_outcome(feature, "failed", "network_error",
                          active_span, log_prefix,
                          extra=f"error_type={type(e).__name__}")
            raise BoundedDownloadError("failed", "network_error") from None
