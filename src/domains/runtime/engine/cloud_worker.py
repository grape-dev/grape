#!/usr/bin/env python3

import asyncio
import random
import json
import os
import sys
import time
import logging
import hashlib
import re

log = logging.getLogger("cloud_worker")

_PROBE_RESOURCE_BUSY_CODE = "130597"
_PROBE_RESOURCE_BUSY_RETRIES_DEFAULT = 3
_PROBE_RESOURCE_BUSY_BACKOFFS_S = (3, 8, 15)
_PROBE_RETRYABLE_HTTP_STATUSES = (408, 425, 429)
_PROBE_CREATE_TRANSIENT_MARKERS = (
    "bad gateway", "gateway timeout", "service unavailable", "overloaded",
    "connection reset", "connection refused", "connection aborted",
    "connection timeout", "connect timeout", "read timeout", "write timeout",
    "request timeout", "timed out", "temporary failure", "temporarily unavailable",
    "name resolution", "could not resolve", "no route to host",
    "network is unreachable", "incomplete chunked", "unexpected eof",
    "eof occurred", "resource busy", "no more resource", "too many requests",
    "name or service not known", "getaddrinfo", "nodename nor servname",
)
_PROBE_CREATE_HTTP_STATUS_RE = re.compile(
    r"\b(?:http(?:/\d(?:\.\d)?)?\s+(?:(?:status|error)\s*)?"
    r"|status(?:_code|\s+code)?\s*[=:]?\s*)"
    r"(\d{3}|5[xX]{2})\b",
    re.I)


def _is_retryable_probe_http_status(status: int) -> bool:
    return (status in _PROBE_RETRYABLE_HTTP_STATUSES
            or 500 <= status <= 599)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)) or default)
    except (TypeError, ValueError):
        return default


class ProbeCleanupFailed(RuntimeError):
    pass


class ProbeCreationFailed(RuntimeError):
    pass


def _auto_probe_max_attempts() -> int:
    return _sandbox_probe_attempts()


def _probe_cleanup_defaults():
    from src.domains.runtime.agents.sandbox.backends.cloud_base import (
        _PROBE_VERSION_TIMEOUT)
    _poll_ms = max(_PROBE_BACKOFF_DEFAULT_MS, _sandbox_probe_backoff_ms())
    return (_sandbox_probe_attempts(), int(_PROBE_VERSION_TIMEOUT),
            max(0.0, _poll_ms / 1000.0))


def _is_retryable_probe_exception(exc: BaseException) -> bool:
    from src.domains.runtime.agents.sandbox.backends.cloud_base import (
        ProbeEngineTimeout, ProbeEngineTransient)
    return isinstance(exc, (ProbeEngineTransient, ProbeEngineTimeout)) or _PROBE_RESOURCE_BUSY_CODE in str(exc)


def _probe_resource_busy_retries() -> int:
    raw = (os.environ.get("PROBE_RESOURCE_RETRIES") or "").strip()
    if not raw:
        return _PROBE_RESOURCE_BUSY_RETRIES_DEFAULT
    try:
        value = int(raw)
    except ValueError:
        log.warning("PROBE_RESOURCE_RETRIES=%r invalid; fallback to default", raw)
        return _PROBE_RESOURCE_BUSY_RETRIES_DEFAULT
    if value < 0:
        log.warning("PROBE_RESOURCE_RETRIES=%s must be >= 0; fallback to default", value)
        return _PROBE_RESOURCE_BUSY_RETRIES_DEFAULT
    if value > _PROBE_RESOURCE_BUSY_RETRIES_DEFAULT:
        log.warning(
            "PROBE_RESOURCE_RETRIES=%s exceeds hard cap %s; clamping to %s",
            value, _PROBE_RESOURCE_BUSY_RETRIES_DEFAULT,
            _PROBE_RESOURCE_BUSY_RETRIES_DEFAULT)
        return _PROBE_RESOURCE_BUSY_RETRIES_DEFAULT
    return value


def _is_retryable_probe_create_exception(exc: BaseException) -> bool:
    from src.domains.runtime.agents.sandbox.backends.cloud_base import (
        _http_status_of, _is_network_failure)
    _chain = []
    _seen: set[int] = set()
    _cur: BaseException | None = exc
    while isinstance(_cur, BaseException) and id(_cur) not in _seen:
        _seen.add(id(_cur))
        _chain.append(_cur)
        _cur = _cur.__cause__ or _cur.__context__
    for _item in _chain:
        _text = str(_item or "")
        if _PROBE_RESOURCE_BUSY_CODE in _text:
            return True
        for _attr in ("code", "error_code"):
            if str(getattr(_item, _attr, "") or "") == _PROBE_RESOURCE_BUSY_CODE:
                return True
        try:
            _status = _http_status_of(_item)
        except Exception:
            _status = 0
        if _status:
            return _is_retryable_probe_http_status(_status)
        _matches = list(_PROBE_CREATE_HTTP_STATUS_RE.finditer(_text))
        if _matches:
            for _match in _matches:
                _token = _match.group(1)
                if _token.lower() == "5xx":
                    return True
                if _is_retryable_probe_http_status(int(_token)):
                    return True
            return False
        if _is_network_failure(_item):
            return True
        _low = _text.lower()
        if any(marker in _low for marker in _PROBE_CREATE_TRANSIENT_MARKERS):
            return True
    return False


def _probe_instance_has_sandbox(inst) -> bool:
    try:
        if getattr(inst, "_sandbox_id", None):
            return True
        if getattr(inst, "_sandbox", None) is not None:
            return True
    except AttributeError:
        return False
    except Exception as _exc:
        log.warning(f"[engine-probe] failed to inspect probe sandbox state, "
                    f"assuming created for cleanup: {_exc}")
        return True
    return False


def _mark_partial_probe_engines(engines: list) -> list:
    out = []
    for engine in engines or []:
        if isinstance(engine, dict):
            marked = dict(engine)
            marked["inconclusive"] = True
            out.append(marked)
        else:
            out.append(engine)
    return out


def _engines_are_partial(engines: list) -> bool:
    return any(isinstance(engine, dict) and engine.get("inconclusive")
               for engine in engines or [])


def _raise_probe_creation_exception(exc: BaseException) -> None:
    from src.domains.runtime.agents.sandbox.backends.cloud_base import (
        ProbeEngineTransient)
    if _is_retryable_probe_create_exception(exc):
        raise ProbeEngineTransient(
            f"probe sandbox create failed: {exc}") from exc
    if isinstance(exc, ProbeCreationFailed):
        raise exc
    raise ProbeCreationFailed(str(exc)) from exc


def _probe_job_failure_result(exc: BaseException, error: str) -> dict | None:
    if (error or "").startswith("probe ledger missing"):
        return {"ledger_missing": True}
    if isinstance(exc, ProbeCreationFailed):
        return {"non_retryable": True, "create_failed": True}
    if isinstance(exc, ProbeCleanupFailed):
        return {"non_retryable": True, "cleanup_failed": True}
    return None


def _format_engine_names(engines: list) -> str:
    return ", ".join(
        str(e.get("engine") or "?") for e in engines or [] if isinstance(e, dict))


def _probe_engines_accept_partial(adapter, inst, label: str) -> list:
    from src.domains.runtime.agents.sandbox.backends.cloud_base import (
        ProbeEngineTransient, probe_engines_or_raise)
    try:
        return probe_engines_or_raise(adapter, inst)
    except ProbeEngineTransient as _exc:
        _partial = getattr(_exc, "engines", None)
        if not _partial:
            raise
        _names = _format_engine_names(_partial)
        log.warning(f"[engine-probe] {label} accepting healthy partial engines "
                    f"({_names or 'unknown'}) after inconclusive probe: {_exc}")
        return _mark_partial_probe_engines(_partial)


def _accept_probe_partial_engines(exc: BaseException, *, label: str,
                                  used: int, limit: int, total: int,
                                  global_limit: int) -> list | None:
    from src.domains.runtime.agents.sandbox.backends.cloud_base import (
        ProbeEngineTransient)
    if not isinstance(exc, ProbeEngineTransient):
        return None
    _partial = getattr(exc, "engines", None)
    if not _partial:
        return None
    log.warning(
        f"[engine-probe] {label} transient retry budget exhausted "
        f"({used}/{limit}, total {total}/{global_limit}); "
        f"accepting healthy partial engines: "
        f"{_format_engine_names(_partial) or 'unknown'}: {exc}")
    return _mark_partial_probe_engines(_partial)


def _probe_attempt_delay(ladder: list, used: int) -> float:
    return ladder[min(used - 1, len(ladder) - 1)] if ladder else 0


def _log_probe_attempt_retry(label: str, *, is_resource: bool,
                             used: int, limit: int, delay: float,
                             ladder: list, exc: BaseException) -> None:
    if is_resource:
        _schedule = "/".join(str(x) for x in ladder) or "0"
        log.warning(f"[engine-probe] {label} resource-busy (130597) probe failure "
                    f"(attempt {used}/{limit}), new sandbox retry in {delay}s "
                    f"(backoff schedule: {_schedule}s): {exc}")
        return
    log.warning(f"[engine-probe] {label} transient probe failure "
                f"(attempt {used}/{limit}), new sandbox retry in {delay}s: {exc}")


def run_probe_attempts(attempt_fn, *, max_attempts: int, backoffs,
                       label: str = "", sleep_fn=None,
                       resource_max_attempts: int | None = None,
                       resource_backoffs=None):
    _sleep = time.sleep if sleep_fn is None else sleep_fn
    _max = max(1, int(max_attempts))
    _res_max = (_max if resource_max_attempts is None
                else max(1, int(resource_max_attempts)))
    _res_ladder = (list(resource_backoffs) if resource_backoffs is not None
                   else list(backoffs or []))
    _counts = {"transient": 0, "resource": 0, "total": 0}
    _global_limit = max(_max, _res_max)
    while True:
        try:
            return attempt_fn()
        except Exception as _exc:
            if not _is_retryable_probe_exception(_exc):
                raise
            _counts["total"] += 1
            _is_resource = _PROBE_RESOURCE_BUSY_CODE in str(_exc)
            _key = "resource" if _is_resource else "transient"
            _counts[_key] += 1
            _limit = _res_max if _is_resource else _max
            _used = _counts[_key]
            _ladder = _res_ladder if _is_resource else list(backoffs or [])
            if _used >= _limit or _counts["total"] >= _global_limit:
                _partial = None
                if not _is_resource:
                    _partial = _accept_probe_partial_engines(
                        _exc, label=label, used=_used, limit=_limit,
                        total=_counts["total"], global_limit=_global_limit)
                if _partial is not None:
                    return _partial
                raise
            _delay = _probe_attempt_delay(_ladder, _used)
            _log_probe_attempt_retry(
                label, is_resource=_is_resource, used=_used, limit=_limit,
                delay=_delay, ladder=_ladder, exc=_exc)
            _sleep(_delay)


def run_probe_template(adapter, pcfg, tid, *, device, label,
                       max_attempts, backoffs, leak_watch=None,
                       sleep_fn=None):
    from src.domains.runtime.agents.sandbox.backends.cloud_base import (
        probe_engines_or_raise)

    def _attempt():
        from src.domains.runtime.agents.sandbox.alert import AlertEngine
        prov = adapter.build_provider(
            audit=None, credential=None, seccomp=None,
            alert_engine=AlertEngine(),
            config=dict(pcfg, template_id=tid))
        inst = None
        _entered = False
        try:
            inst = prov.create_sandbox(
                task_id=f"probe-{device[:12]}-{tid[:8]}",
                template_id=tid, purpose="probe")
            with inst:
                _entered = True
                return probe_engines_or_raise(adapter, inst)
        except Exception as _exc:
            if (not _entered
                    and (inst is None or not _probe_instance_has_sandbox(inst))):
                _raise_probe_creation_exception(_exc)
            raise
        finally:
            if inst is not None and (_entered or _probe_instance_has_sandbox(inst)):
                _cleanup_probe_template_sandbox(
                    adapter, pcfg, inst, tid, leak_watch=leak_watch)

    return run_probe_attempts(
        _attempt, max_attempts=max_attempts, backoffs=backoffs,
        label=label, sleep_fn=sleep_fn,
        resource_max_attempts=_probe_resource_busy_retries() + 1,
        resource_backoffs=_PROBE_RESOURCE_BUSY_BACKOFFS_S)


def _cleanup_probe_template_sandbox(adapter, pcfg, inst, tid, *,
                                    leak_watch=None) -> None:
    _sid, _sid_error = _read_probe_sandbox_id(inst, f"template {tid[:24]}")
    _cleaned = wait_probe_cleanup(
        inst, label=f"template {tid[:24]}",
        fallback_kill=(lambda: adapter.kill_sandbox(pcfg, _sid)) if _sid else None)
    if _sid and leak_watch is not None:
        try:
            leak_watch.add(_sid)
        except Exception as _lw_exc:
            log.warning(
                f"[probe-cleanup] template {tid[:24]} leak_watch.add failed "
                f"for sandbox {_sid}: {_lw_exc}")
    if not _cleaned:
        raise ProbeCleanupFailed(
            f"probe cleanup failed for template {tid[:24]}"
            + (f"; sandbox_id read failed: {_sid_error}" if _sid_error else ""))


def _probe_cleanup_options(kill_attempts, timeout_sec, poll_sec):
    if kill_attempts is None or timeout_sec is None or poll_sec is None:
        _default_kills, _default_timeout, _default_poll = _probe_cleanup_defaults()
        if kill_attempts is None:
            kill_attempts = _default_kills
        if timeout_sec is None:
            timeout_sec = _default_timeout
        if poll_sec is None:
            poll_sec = _default_poll
    return (max(1, int(kill_attempts)), max(0, int(timeout_sec)),
            float(poll_sec))


def _probe_cleanup_alive(inst, label):
    if hasattr(inst, "is_running"):
        try:
            _running = inst.is_running()
        except Exception as _exc:
            log.warning(f"[probe-cleanup] {label} liveness check failed: {_exc}")
            return None
        if _running is None:
            return None
        return bool(_running)
    if hasattr(inst, "_killed"):
        return not bool(getattr(inst, "_killed", False))
    return None


def _read_probe_sandbox_id(inst, label: str) -> tuple[str, Exception | None]:
    try:
        return str(getattr(inst, "sandbox_id", "") or ""), None
    except Exception as _exc:
        log.warning(f"[probe-cleanup] {label} sandbox_id read failed: {_exc}")
        return "", _exc


def wait_probe_cleanup(inst, *, label: str, fallback_kill=None,
                       kill_attempts: int | None = None,
                       timeout_sec: int | None = None,
                       poll_sec: float | None = None,
                       sleep_fn=None, clock_fn=None) -> bool:
    _kill_attempts, _timeout, _poll = _probe_cleanup_options(
        kill_attempts, timeout_sec, poll_sec)
    _sleep = time.sleep if sleep_fn is None else sleep_fn
    _now = time.monotonic if clock_fn is None else clock_fn
    _deadline = _now() + _timeout
    _attempts = 0
    _killed_confirmed = bool(getattr(inst, "_killed", False))
    while True:
        _state = _probe_cleanup_alive(inst, label)
        if _killed_confirmed and _state is False:
            log.info(f"[probe-cleanup] {label} confirmed cleaned")
            return True
        if _attempts >= 1 and _now() >= _deadline:
            log.warning(f"[probe-cleanup] {label} cleanup timeout after {_timeout}s")
            return False
        if _attempts < _kill_attempts:
            _attempts += 1
            _killed = False
            try:
                _killed = bool(inst.kill())
            except Exception as _ke:
                log.warning(f"[probe-cleanup] {label} kill failed: {_ke}")
            if not _killed and fallback_kill is not None:
                try:
                    _killed = bool(fallback_kill())
                except Exception as _ke:
                    log.warning(f"[probe-cleanup] {label} fallback kill failed: {_ke}")
            if _killed:
                _killed_confirmed = True
            _state = _probe_cleanup_alive(inst, label)
            if _killed_confirmed and _state is False:
                log.info(f"[probe-cleanup] {label} confirmed cleaned")
                return True
        elif _state is None:
            log.warning(f"[probe-cleanup] {label} cleanup unverifiable")
            return False
        _remaining = _deadline - _now()
        if _remaining <= 0:
            log.warning(f"[probe-cleanup] {label} cleanup timeout after {_timeout}s")
            return False
        _sleep(min(_poll, _remaining))


_SANDBOX_CLI_PROBE = (
    'for c in grape /tmp/pylibs/bin/grape /usr/local/bin/grape /opt/grape/.venv/bin/grape; do '
    'if command -v "$c" >/dev/null 2>&1 || [ -x "$c" ]; then echo "FOUND:$c"; '
    '"$c" --version 2>/dev/null | tail -1; exit 0; fi; done; exit 3')

_SANDBOX_CLI_PROBE_TIMEOUT_S = 5.0


def probe_sandbox_cli(sandbox) -> dict:
    run = getattr(sandbox, "run_cmd", None)
    if run is None:
        return {"status": "unknown", "binary": "", "version": "",
                "detail": "sandbox has no run_cmd"}
    from src.domains.runtime.engine import cli_version_guard as _cv
    try:
        ec, out = run(_SANDBOX_CLI_PROBE, timeout=_SANDBOX_CLI_PROBE_TIMEOUT_S)
    except Exception as e:
        return {"status": "unknown", "binary": "", "version": "", "detail": str(e)}
    text = (out or "").strip()
    if ec == 3 or not text.startswith("FOUND:"):
        return {"status": "missing", "binary": "", "version": "", "detail": text[:200]}
    lines = text.splitlines()
    binary = lines[0][len("FOUND:"):].strip()
    version = lines[1].strip() if len(lines) > 1 else ""
    chk = _cv.check(version=version)
    chk_status = chk.get("status") or "unknown"
    status = chk_status if chk_status in ("ok", "stale", "unknown") else "unknown"
    return {"status": status, "binary": binary, "version": version,
            "floor": chk.get("floor") or "",
            "detail": chk.get("detail") or ""}
def _auto_template_probe_enabled() -> bool:
    return str(os.environ.get("CLOUD_WORKER_AUTO_TEMPLATE_PROBE", "0")).strip().lower() in (
        "1", "true", "yes", "on")



_pending_state_reports: set = set()

_LOG_MERGE_WINDOW_SECONDS = 20.0


def _merged_buffer_due(opened_at, now) -> bool:
    try:
        _opened = float(opened_at or 0)
        _now = float(now)
    except (TypeError, ValueError):
        return False
    if _opened <= 0:
        return False
    return (_now - _opened) >= _LOG_MERGE_WINDOW_SECONDS

_WORKER_ERROR_FRAME_EMPTY_ANCHOR = "_grape_runtime_worker_error_frame_empty_total"
_worker_error_frame_empty_total = None
_ERROR_CODE_ALLOWLIST = frozenset({
    "empty_payload", "engine_error", "timeout", "killed", "oom", "crash", "other",
    "credential_username_mismatch", "egress_blocked", "silent_timeout",
    "no_progress", "llm_waf_blocked", "skill_materialize_failed",
})


def _get_error_frame_empty_counter():
    global _worker_error_frame_empty_total
    if _worker_error_frame_empty_total is not None:
        return _worker_error_frame_empty_total
    try:
        from src.domains.insight import public as _obs_public
        _reg = _obs_public.prometheus_registry()
        _existing = getattr(_reg, _WORKER_ERROR_FRAME_EMPTY_ANCHOR, None)
        if _existing is not None:
            _worker_error_frame_empty_total = _existing
            return _existing
        from prometheus_client import Counter
        _counter = Counter(
            "worker_error_frame_empty_total",
            "engine error frames received with empty payload (issue #4802)",
            ["engine", "error_code"], registry=_reg)
        try:
            setattr(_reg, _WORKER_ERROR_FRAME_EMPTY_ANCHOR, _counter)
        except Exception:
            pass
        _worker_error_frame_empty_total = _counter
    except Exception as _e:
        log.warning(f"worker_error_frame_empty_total counter unavailable: "
                    f"{type(_e).__name__}: {_e}")
        _worker_error_frame_empty_total = None
    return _worker_error_frame_empty_total


def _inc_error_frame_empty(engine: str, error_code: str) -> None:
    _counter = _get_error_frame_empty_counter()
    if _counter is None:
        return
    try:
        _counter.labels(
            engine=str(engine or "").strip() or "unknown",
            error_code=_normalize_error_code(error_code)).inc()
    except Exception:
        pass


def _normalize_error_code(code) -> str:
    # 先折别名再按白名单收敛：``sigkill`` / ``oom_killed`` 必须落到 ``killed`` /
    # ``oom``，否则在语义判定前就被折成 ``other``，真实信号与 OOM 会退化为空帧。
    from src.domains.runtime.engine.result_flags import canonical_engine_code
    _c = canonical_engine_code(code)
    return _c if _c in _ERROR_CODE_ALLOWLIST else "other"


def _build_error_frame_result(data) -> dict:
    from src.domains.runtime.engine.payload_guard import redact as _redact
    from src.domains.runtime.engine.result_flags import (
        EMPTY_ERROR_FRAME_REASON, EMPTY_PAYLOAD_CODE)
    _raw_type = type(data).__name__
    _raw_frame = _redact(repr(data))[:500]
    _engine_kind = ""
    _upstream_retriable = None
    _upstream_action = ""
    _upstream_label = ""
    if isinstance(data, dict):
        _raw_text = str(data.get("message") or data.get("error") or "").strip()
        _error_code = str(data.get("error_code") or "").strip()
        _engine_kind = str(data.get("error_kind") or "").strip()
        # 引擎显式给出的重试侧（含 retriable=False）是有效结论，产出帧原样保留，
        # 收口不因退出码或错误码语义覆盖它。
        if isinstance(data.get("retriable"), bool):
            _upstream_retriable = data["retriable"]
        _upstream_action = str(data.get("suggested_action") or "").strip()
        _upstream_label = str(data.get("action_label") or "").strip()
        # [复审 Optional-1 脱敏顺序] 必须「先全文打码再取尾部」：先截断后打码时，
        # 截断点若落在凭据值内部，键名被截掉，而键值规则依赖键名匹配 →
        # 值片段原样外泄（实跑 stderr="token=<18 位值>"+1990×"z" 复现）。
        # 打码后的尾部天然 ≤2000B（占位符不含凭据），长度上限不变。
        _stderr_hint = _redact(str(data.get("stderr") or "").strip())[-2000:]
    else:
        _blank = data is None or (
            isinstance(data, (str, bytes, list, tuple, set, frozenset)) and not data)
        _raw_text = "" if _blank else str(data).strip()
        _error_code = ""
        _stderr_hint = ""
    _empty = not _raw_text
    if _empty:
        _error_code = _error_code or EMPTY_PAYLOAD_CODE
        _msg = (f"{EMPTY_ERROR_FRAME_REASON} "
                f"(raw_type={_raw_type}, raw={_raw_frame})")
    else:
        _error_code = _error_code or "engine_error"
        _msg = _redact(_raw_text)
    if _stderr_hint:
        _msg = f"{_msg} | stderr: {_stderr_hint}"
    _code = _normalize_error_code(_error_code)
    # 引擎给出的错误码/分类是失败归因的一手证据；exit_code=-1 只是
    # fail_task 的哨兵，不携带信号证据，收口按帧分类归因而不是按 -1 推断。
    # 只会把帧分类落到可识别的引擎码上，未识别码仍交回退出码与文案推断。
    from src.domains.runtime.engine.result_flags import engine_error_frame_hints
    _semantics = engine_error_frame_hints(_code, _engine_kind)
    _kind = _engine_kind or (
        _code if _code not in (EMPTY_PAYLOAD_CODE, "engine_error", "other")
        else (EMPTY_PAYLOAD_CODE if _empty else "engine_error"))
    _frame = {
        "frame_type": "error",
        "error_code": _code,
        "raw_type": _raw_type,
        "message": _msg,
        "error_source": "turn_error",
        "synthetic": False,
        "error_kind": _kind,
    }
    _frame.update(_semantics)
    if _upstream_retriable is not None:
        _frame["retriable"] = _upstream_retriable
        if not _upstream_action:
            from src.domains.runtime.engine.transient_retry import (
                TASK_FAILURE, TRANSIENT, failure_hints)
            _hints = failure_hints(TRANSIENT if _upstream_retriable else TASK_FAILURE)
            _frame["suggested_action"] = _hints["suggested_action"]
            _frame["action_label"] = _hints["action_label"]
    if _upstream_action:
        _frame["suggested_action"] = _upstream_action
    if _upstream_label:
        _frame["action_label"] = _upstream_label
    if _stderr_hint:
        _frame["stderr"] = _stderr_hint
    return {
        "_error": _msg,
        "_raw_frame": _raw_frame,
        "_error_frame": True,
        "_error_frame_empty": _empty,
        "_error_code": _code,
        "error_type": _frame.get("error_type", ""),
        "error_source": "turn_error",
        "raw_type": _raw_type,
        # 一手错误帧交给上报链路（agent._report_error_evidence）随 fail 透传，
        # 服务端 failure_info 据此按结构化分类码归因，而不是只看文案与退出码。
        "error_frames": [_frame],
    }


def _result_is_error(result) -> bool:
    from src.domains.runtime.engine.result_flags import result_is_error
    return result_is_error(result)


def _sanitize_skill_materialize_detail(text) -> str:
    from src.domains.runtime.agents.common.skill_obs import sanitize_obs_error_text
    return sanitize_obs_error_text(text)


def _build_skill_materialize_failure_result(exc) -> dict:
    from src.domains.runtime.agents.materializer import SKILL_MATERIALIZE_FAILED
    code = str(getattr(exc, "error_code", "") or SKILL_MATERIALIZE_FAILED)
    detail = _sanitize_skill_materialize_detail(str(exc)) or "skill materialize failed"
    frame = {
        "frame_type": "error",
        "error_code": code,
        "error_type": "SkillMaterializeError",
        "phase": "workspace",
        "message": detail,
        "error_source": "worker_materializer",
        "error_kind": "skill_materialize_failed",
    }
    diag = {"error_code": code, "message": detail}
    return {
        "_error": f"skill materialize failed [{code}]: {detail}",
        "_error_code": code,
        "error_frames": [frame],
        "diagnostics": [diag],
    }


def _apply_task_skill_obs_candidates(env, task):
    if not isinstance(env, dict) or not isinstance(task, dict):
        return env
    raw = task.get("skill_obs_url_candidates")
    if isinstance(raw, (list, tuple)):
        value = ",".join(str(item).strip() for item in raw if str(item).strip())
    else:
        value = str(raw or "").strip()
    if value:
        env.setdefault("SKILL_OBS_URL_CANDIDATES", value)
    return env


def _sandbox_status_error_summary(result) -> str:
    """从任务结果提取脱敏后的错误摘要，供 sandbox last_error 落库。"""
    if not isinstance(result, dict):
        return ""
    from src.domains.runtime.engine.payload_guard import redact as _redact
    _code = str(result.get("_error_code") or result.get("error_code")
                or "").strip().upper()
    _msg = str(result.get("_error") or result.get("detail") or "").strip()
    if not _msg:
        _errs = result.get("errors") or result.get("error_frames") or []
        if isinstance(_errs, (list, tuple)) and _errs:
            _first = _errs[0]
            if isinstance(_first, dict):
                _msg = str(_first.get("message") or _first.get("error_code") or "")
            else:
                _msg = str(_first)
    if not _code:
        for _frame in (result.get("error_frames") or []):
            if isinstance(_frame, dict) and _frame.get("error_code"):
                _code = str(_frame.get("error_code")).upper()
                break
    _parts = []
    if _code:
        _parts.append(f"error_code={_code}")
    if _msg:
        _parts.append(_msg)
    if not _parts:
        return ""
    _text = " ".join(_parts)
    try:
        _text = _probe_redact_text(_text)
    except Exception:
        _text = _redact(_text)
    return _text[:300]


_FORWARD_EVENT_TYPES = ("step_start", "tool_use", "tool_result", "tool_finish", "error")


def _forward_event_message(evt_type, data):
    if evt_type in _FORWARD_EVENT_TYPES:
        return {"type": evt_type, "data": data}
    return None


def _bootstrap_log_detail(*, elapsed_ms, repo_state: str, repo_dir: str,
                          asset_root: str = "") -> str:
    fields = [
        f"bootstrap_ms={int(elapsed_ms)}",
        f"bootstrap_repo_state={repo_state or 'unknown'}",
        f"bootstrap_repo_dir={repo_dir or '-'}",
    ]
    if asset_root:
        fields.append(f"bootstrap_asset_root={asset_root}")
    return " ".join(fields)


async def _cloud_repo_state(sandbox) -> str:
    _public = getattr(sandbox, "repo_state", None)
    if callable(_public):
        try:
            return await asyncio.to_thread(_public)
        except Exception as _e:
            log.warning(f"bootstrap repo probe failed: {_e}")
            return "unknown"
    _probe = getattr(sandbox, "_is_repo_cloned", None)
    if not callable(_probe):
        return "unknown"
    try:
        return "cloned" if await asyncio.to_thread(_probe) else "empty"
    except Exception as _e:
        log.warning(f"bootstrap repo probe failed: {_e}")
        return "unknown"


if sys.version_info < (3, 10):
    print(f"cloud_worker requires Python >= 3.10 (got {sys.version.split()[0]}).", file=sys.stderr)
    sys.exit(1)


def probe_retry_wait(*, pending: int, backoff: int, evidence_age: float,
                     evidence_ttl: int, evidence_refresh: int) -> int:
    _wait = max(int(backoff or 0), 1)
    if not pending:
        return _wait
    if float(evidence_age or 0) >= max(int(evidence_ttl or 0), 1):
        return min(_wait, max(int(evidence_refresh or 0), 1))
    return _wait


def _load_config() -> dict:
    config = {}
    config["provider"] = os.environ.get("CLOUD_WORKER_PROVIDER", "devbox")
    config["server_url"] = os.environ.get("CLOUD_WORKER_SERVER_URL", "http://127.0.0.1:3000")
    config["device_name"] = os.environ.get("CLOUD_WORKER_DEVICE_NAME", "")
    config["poll_interval"] = float(os.environ.get("CLOUD_WORKER_POLL_INTERVAL", "3"))
    config["claim_wait_seconds"] = float(
        os.environ.get("CLOUD_WORKER_CLAIM_WAIT_SECONDS", "30"))
    config["heartbeat_interval"] = float(os.environ.get("CLOUD_WORKER_HEARTBEAT_INTERVAL", "15"))
    config["max_concurrent"] = int(os.environ.get("CLOUD_WORKER_MAX_CONCURRENT", "20"))
    config["tags"] = ["all"]

    config["refresh_base_interval"] = float(os.environ.get(
        "CLOUD_WORKER_REFRESH_BASE_INTERVAL",
        str(config.get("refresh_base_interval", 60))))
    config["refresh_fail_threshold"] = int(os.environ.get(
        "CLOUD_WORKER_REFRESH_FAIL_THRESHOLD",
        str(config.get("refresh_fail_threshold", 3))))
    config["refresh_max_interval"] = float(os.environ.get(
        "CLOUD_WORKER_REFRESH_MAX_INTERVAL",
        str(config.get("refresh_max_interval", 600))))

    config["enabled"] = os.environ.get(
        "CLOUD_WORKER_ENABLED",
        str(config.get("enabled", True)).lower(),
    ).lower() in ("true", "1", "yes")

    return config


def _expand_templates(templates: list[dict]) -> list[dict]:
    runtimes = []
    _used_slugs: dict = {}
    from src.domains.runtime.agents.sandbox.backends import get_adapter
    def _platform_priority(platform: str) -> int:
        adapter = get_adapter(platform)
        return getattr(adapter, "priority", 100) if adapter else 999
    def _re_slug(_s: str, max_len: int = 16) -> str:
        import re as _re
        _s = _re.sub(r"[^a-z0-9]+", "-", (_s or "").strip().lower()).strip("-")
        if not _s:
            return ""
        if len(_s) > max_len:
            _m = _re.search(r"(\d+)$", _s)
            _tail = _m.group(1) if _m else _s[-3:]
            _s = (_s[: max_len - len(_tail) - 1] + "-" + _tail)[:max_len].strip("-")
        return _s
    def _tpl_slug(t: dict) -> str:
        _s = _re_slug(t.get("name") or "")
        return _s or f"t{t.get('id', 0)}"
    for t in sorted(templates, key=lambda t: (
        _platform_priority(t.get("platform", "")),
        0 if t.get("scope") == "global" else 1,
        t.get("provider_id", 0),
        t.get("template_id", ""),
    )):
        _provider_id = t.get("provider_id", 0)
        _platform = t.get("platform", "")
        _scope = (t.get("scope", "global") or "global").lower()
        if _scope == "system":
            _scope = "global"
        if not _platform or _platform == "disabled":
            continue
        # 平台扫描已标记缺失/失败的模板不再展开；调用方若带统一模型派生字段，
        # 以同一可用性口径兜底（旧 Worker 列表缺这些字段时仍按 source_status 过滤）。
        if str(t.get("source_status") or "").strip().lower() in ("missing", "failed"):
            continue
        if t.get("available_for_task") is False:
            continue
        _eff_status = str(t.get("effective_status") or "").strip().lower()
        if _eff_status and _eff_status != "published":
            continue
        engines_raw = t.get("engines", "[]")
        try:
            _engines = json.loads(engines_raw) if isinstance(engines_raw, str) else (engines_raw or [])
        except Exception:
            _engines = []
        _agent_tags = ["all"] if _scope == "global" else []
        _provider_name = t.get("provider_name", "") or _platform
        _prov_s = _re_slug(_provider_name) or _platform
        _tpl_db_id = t.get("id", 0) or 0
        _tpl_s = _tpl_slug(t)
        if _tpl_s in _used_slugs and _used_slugs[_tpl_s] != _tpl_db_id:
            _tpl_s = f"t{_tpl_db_id}"
        _used_slugs[_tpl_s] = _tpl_db_id
        for _engine_type in _engines:
            _ri = json.dumps({
                "engine_type": _engine_type,
                "platform": _platform,
                "provider_id": _provider_id,
                "provider_name": _provider_name,
                "template_id": t.get("template_id", ""),
                "template_db_id": _tpl_db_id,
                "template_uid": t.get("template_uid", ""),
                "provider_uid": t.get("provider_uid", ""),
                "template_name": t.get("name", ""),
                "preinstalled": t.get("preinstalled", ""),
                "description": t.get("description", ""),
                "disk_size_mb": t.get("disk_size_mb", 0),
            })
            _rt_entry = {
                "name": f"{_engine_type}:{_tpl_s}:{_prov_s}:{_provider_id}",
                "version": "",
                "healthy": True,
                "installed": True,
                "cli_path": "",
                "provider": _provider_name,
                "runtime_type": "cloud",
                "runtime_info": _ri,
                "agent_tags": _agent_tags,
            }
            _model = _template_model(_engine_type)
            if _model:
                _rt_entry["model"] = _model
            runtimes.append(_rt_entry)
    return runtimes



_provider_configs: dict = {}


def _cred_state_dir() -> str:
    key = os.environ.get("CLOUD_WORKER_CREDENTIAL_UID", "").strip()
    if not key:
        return "/var/lib/grape/cloud-worker"
    return f"/var/lib/grape/cloud-worker/workers/{key[:8]}"


def _provider_configs_cache_path() -> str:
    return os.path.join(_cred_state_dir(), "provider-configs.json")


def _ssl_cert_dir() -> str:
    return _cred_state_dir()


def _whoami_json_path() -> str:
    return os.path.join(_cred_state_dir(), "whoami.json")


def _probe_state_json_path() -> str:
    return os.path.join(_cred_state_dir(), "probe-state.json")

_PROBE_OUTBOX_LOCK = __import__("threading").Lock()
_PROBE_OUTBOX_MAX_ATTEMPTS = 10


def _probe_outbox_path() -> str:
    return os.path.join(_cred_state_dir(), "probe-results.jsonl")


def _probe_outbox_read() -> list[dict]:
    path = _probe_outbox_path()
    if not os.path.exists(path):
        return []
    out = []
    try:
        with _PROBE_OUTBOX_LOCK:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = (line or "").strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                        if isinstance(rec, dict) and rec.get("job_id"):
                            out.append(rec)
                    except (ValueError, TypeError) as _be:
                        log.debug(f"[probe-job] outbox bad line skipped: {_be}")
                        continue
    except Exception as e:
        log.warning(f"[probe-job] outbox read failed: {e}")
    return out


def _probe_outbox_rewrite(records: list[dict]) -> None:
    path = _probe_outbox_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with _PROBE_OUTBOX_LOCK:
            with open(tmp, "w", encoding="utf-8") as f:
                for rec in records:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            try:
                os.chmod(path, 0o600)
            except Exception as _ce:
                log.debug(f"[probe-job] outbox chmod 0600 failed: {_ce}")
    except Exception as e:
        log.warning(f"[probe-job] outbox write failed: {e}")


def _probe_outbox_put(record: dict) -> None:
    records = [r for r in _probe_outbox_read() if r.get("job_id") != record.get("job_id")]
    records.append(record)
    _probe_outbox_rewrite(records)


def _probe_outbox_ack(job_id: str) -> None:
    records = [r for r in _probe_outbox_read() if r.get("job_id") != job_id]
    _probe_outbox_rewrite(records)


def _sandbox_server_cache_path() -> str:
    return os.path.join(_cred_state_dir(), "sandbox-server.json")


def _read_sandbox_server_cache() -> dict:
    try:
        import json as _json
        with open(_sandbox_server_cache_path(), "r", encoding="utf-8") as f:
            _d = _json.load(f)
        return _d if isinstance(_d, dict) else {}
    except Exception:
        return {}


def _write_sandbox_server_cache(provider_id: "int | str", url: str) -> None:
    if not url:
        return
    import json as _json
    _key = str(provider_id or "")
    if not _key or _key == "0":
        return
    try:
        _d = _read_sandbox_server_cache()
        if _d.get(_key) == url:
            return
        _d[_key] = url
        os.makedirs(os.path.dirname(_sandbox_server_cache_path()), exist_ok=True)
        with open(_sandbox_server_cache_path(), "w", encoding="utf-8") as f:
            _json.dump(_d, f)
        os.chmod(_sandbox_server_cache_path(), 0o600)
    except Exception as _e:
        log.warning(f"sandbox server cache write failed: {_e}")


def _sandbox_server_candidates(provider_id: "int | str", task: "dict | None" = None) -> list:
    cands, seen = [], set()

    def _add(u):
        v = str(u or "").strip().rstrip("/")
        if v and v not in seen:
            seen.add(v)
            cands.append(v)

    _add(os.environ.get("CLOUD_WORKER_SANDBOX_SERVER_URL"))
    _pc = _provider_configs.get(provider_id) or _provider_configs.get(str(provider_id)) or {}
    _add(_pc.get("sandbox_server_url"))
    _extra = (_pc.get("extra_config") or {}) if isinstance(_pc, dict) else {}
    if isinstance(_extra, dict):
        _add(_extra.get("sandbox_server_url"))
    _add(_read_sandbox_server_cache().get(str(provider_id)))
    if isinstance(task, dict):
        _add(task.get("sandbox_server_url"))
    _add(os.environ.get("CLOUD_WORKER_SERVER_URL"))
    _add(os.environ.get("RUNTIME_SERVER_URL"))
    return cands


def _sandbox_base_is_private(url: str) -> bool:
    import ipaddress as _ipa
    from urllib.parse import urlsplit as _us
    try:
        host = (_us(str(url or "")).hostname or "").lower()
    except Exception:
        return False
    if not host:
        return False
    if host == "localhost" or host.startswith("127."):
        return True
    try:
        return _ipa.ip_address(host).is_private
    except ValueError:
        return False


_SANDBOX_SERVICE_BASE_ENV_KEYS = (
    "GRAPE_VCS_BASE_URL", "GRAPE_ISSUE_BASE_URL", "GRAPE_A2A_BASE_URL",
    "GRAPE_SERVER_URL", "RUNTIME_SERVER_URL",
)


def _normalize_service_base_env_to_winner(env: dict, winner: str) -> dict:
    if not winner:
        return env
    _normalized = {}
    for _key in _SANDBOX_SERVICE_BASE_ENV_KEYS:
        _val = (env.get(_key) or "").strip()
        if _val and _sandbox_base_is_private(_val):
            env[_key] = winner
            _normalized[_key] = _val
    if _normalized:
        try:
            import json as _json_src
            _sources = _json_src.loads(env.get("GRAPE_BASE_URL_SOURCES") or "{}")
            for _k, _old in _normalized.items():
                _sources[_k] = f"sandbox_winner_normalized(from {_old})"
            env["GRAPE_BASE_URL_SOURCES"] = _json_src.dumps(
                _sources, ensure_ascii=False, sort_keys=True)
        except Exception:
            pass
        log.info("cloud_worker: sandbox winner normalized service base env "
                 f"{sorted(_normalized)} -> {winner}")
    return env


_PROBE_MAX_ATTEMPTS_CAP = 3
_PROBE_BACKOFF_DEFAULT_MS = 500
_EGRESS_PROBE_BUDGET_DEFAULT = 15.0


class _EgressProbeResult(tuple):

    def __new__(cls, ok, message, url, kind, meta=None):
        obj = super().__new__(cls, (ok, message, url, kind))
        obj.meta = dict(meta or {})
        return obj


def _probe_endpoint_display(url: str) -> str:
    from urllib.parse import urlsplit as _us
    from src.domains.runtime.engine.payload_guard import redact as _redact
    try:
        parts = _us(str(url or ""))
        host = (parts.hostname or "").lower()
        port = parts.port
        path = parts.path or "/"
    except Exception:
        return "invalid-endpoint"
    if not host:
        return "invalid-endpoint"
    internal = _sandbox_base_is_private(url) or _host_is_internal(host)
    shown_host = "redacted-host" if internal else host
    if port:
        shown_host = f"{shown_host}:{port}"
    return _redact(f"{shown_host}{path}")


_INTERNAL_HOST_SUFFIXES = (
    ".local", ".internal", ".svc", ".cluster.local", ".lan",
    ".localdomain", ".home.arpa",
)


def _host_is_internal(host: str) -> bool:
    import ipaddress as _ipa
    h = str(host or "").strip().strip("[]").rstrip(".").lower()
    if not h:
        return False
    if h == "localhost" or "." not in h:
        return True
    if h.endswith(_INTERNAL_HOST_SUFFIXES):
        return True
    try:
        ip = _ipa.ip_address(h)
        return bool(ip.is_private or ip.is_loopback or ip.is_link_local)
    except ValueError:
        return False


def _probe_redact_text(text: str, probe_url: str = "") -> str:
    """探测错误文本脱敏：替换探针 URL、私网 IP、内部域名和裸主机名。"""
    import ipaddress as _ipa
    import re as _re_r
    from urllib.parse import urlsplit as _us
    from src.domains.runtime.engine.payload_guard import redact as _redact
    import uuid as _uuid
    _HOST_TOKEN = f"\x01rh:{_uuid.uuid4().hex}\x02"
    s = str(text or "")
    if not s:
        return ""
    s = s.replace("redacted-host", _HOST_TOKEN)
    _raw_url = str(probe_url or "")
    if _raw_url:
        _display = _probe_endpoint_display(_raw_url).replace(
            "redacted-host", _HOST_TOKEN)
        s = s.replace(_raw_url, _display)
        try:
            _raw_host = (_us(_raw_url).hostname or "").strip().lower()
        except Exception:
            _raw_host = ""
        if _raw_host and _host_is_internal(_raw_host):
            s = _re_r.sub(
                r"(?i)(?<![A-Za-z0-9.-])" + _re_r.escape(_raw_host)
                + r"(?![A-Za-z0-9.-])", lambda _m: _HOST_TOKEN, s)

    def _ip_repl(match):
        token = match.group(0)
        try:
            ip = _ipa.ip_address(token)
        except ValueError:
            return token
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast):
            return _HOST_TOKEN
        return token

    s = _re_r.sub(
        r"(?<![\d.])[0-9]{1,3}(?:\.[0-9]{1,3}){3}(?![\d.])", _ip_repl, s)
    s = _re_r.sub(
        r"(?i)\b(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
        r"(?:local|internal|svc|lan|localdomain|home\.arpa)\b",
        lambda _m: _HOST_TOKEN, s)
    s = _re_r.sub(
        r"(?i)\b(?:[a-z0-9-]+\.){0,2}cluster\.local\b",
        lambda _m: _HOST_TOKEN, s)
    s = _re_r.sub(r"(?i)\blocalhost\b", lambda _m: _HOST_TOKEN, s)

    def _host_token_repl(match):
        token = match.group(2)
        if _host_is_internal(token):
            return (match.group(0)[:match.start(2) - match.start(0)]
                    + _HOST_TOKEN)
        return match.group(0)

    # Phrases whose following token is always a host position: no word
    # blacklist, otherwise real single-label hosts (redis/timed/port/out)
    # would leak.
    s = _re_r.sub(
        r"(?i)\b(could not resolve host:|failed to connect to|"
        r"connected to|host[=:])\s*([A-Za-z0-9_.-]+)",
        _host_token_repl, s)

    # "Resolving <host>:<port>" is a host only when followed by :port;
    # "Resolving timed out ..." is curl prose and must not be touched.
    def _resolving_host_repl(match):
        token = match.group(1)
        if _host_is_internal(token):
            return (match.group(0)[:match.start(1) - match.start(0)]
                    + _HOST_TOKEN)
        return match.group(0)

    s = _re_r.sub(
        r"(?i)\bresolving\s+([A-Za-z0-9_.-]+)(?=:\d+)",
        _resolving_host_repl, s)
    s = s.replace(_HOST_TOKEN, "redacted-host")
    return _redact(s)


def _probe_error_type(http_code: str, curl_rc: str, text: str = "") -> str:
    low = str(text or "").lower()
    dns_cue = (
        "could not resolve" in low
        or "resolving timed out" in low
        or "failed to resolve" in low
        or "name resolution" in low
        or "unable to resolve" in low
        or "no such host" in low
    )
    if dns_cue:
        if str(curl_rc) == "28" or "timed out" in low:
            return "dns_timeout"
        return "dns_resolve"
    if str(curl_rc) == "6":
        return "dns_resolve"
    if str(curl_rc) == "28":
        return "timeout"
    if str(curl_rc) == "7":
        return "connect_failed"
    if http_code and str(http_code) != "000":
        return f"http_{http_code}"
    return "curl_error"


class _EgressProbeBudget:

    def __init__(self, total_seconds: float):
        self._total = max(0.0, float(total_seconds))
        self._used = 0.0

    def remaining(self) -> float:
        return max(0.0, self._total - self._used)

    def deadline(self) -> float:
        return time.monotonic() + self.remaining()

    def account(self, started_at: float) -> None:
        self._used += max(0.0, time.monotonic() - started_at)


def _egress_probe_budget_seconds() -> float:
    try:
        value = float(os.environ.get(
            "CLOUD_WORKER_SANDBOX_PROBE_BUDGET", str(_EGRESS_PROBE_BUDGET_DEFAULT))
            or _EGRESS_PROBE_BUDGET_DEFAULT)
    except (TypeError, ValueError):
        value = _EGRESS_PROBE_BUDGET_DEFAULT
    if value <= 0:
        return _EGRESS_PROBE_BUDGET_DEFAULT
    return min(_EGRESS_PROBE_BUDGET_DEFAULT, value)


def _sandbox_probe_attempts() -> int:
    raw = (os.environ.get("CLOUD_WORKER_SANDBOX_PROBE_ATTEMPTS") or "").strip()
    if not raw:
        return _PROBE_MAX_ATTEMPTS_CAP
    try:
        value = int(raw)
    except ValueError:
        log.warning("CLOUD_WORKER_SANDBOX_PROBE_ATTEMPTS=%r invalid; "
                    "fallback to default attempts", raw)
        return _PROBE_MAX_ATTEMPTS_CAP
    if value < 1:
        log.warning("CLOUD_WORKER_SANDBOX_PROBE_ATTEMPTS=%s must be >= 1; "
                    "fallback to default attempts", value)
        return _PROBE_MAX_ATTEMPTS_CAP
    return min(value, _PROBE_MAX_ATTEMPTS_CAP)


def _sandbox_probe_backoff_ms() -> int:
    raw = (os.environ.get("CLOUD_WORKER_SANDBOX_PROBE_BACKOFF_MS") or "").strip()
    if not raw:
        return _PROBE_BACKOFF_DEFAULT_MS
    try:
        value = int(raw)
    except ValueError:
        log.warning("CLOUD_WORKER_SANDBOX_PROBE_BACKOFF_MS=%r invalid; "
                    "fallback to default backoff", raw)
        return _PROBE_BACKOFF_DEFAULT_MS
    if value < 0:
        log.warning("CLOUD_WORKER_SANDBOX_PROBE_BACKOFF_MS=%s must be >= 0; "
                    "fallback to default backoff", value)
        return _PROBE_BACKOFF_DEFAULT_MS
    return value


def _probe_transient_backoffs(max_attempts: int) -> list[float]:
    _backoff_s = max(0.0, _sandbox_probe_backoff_ms() / 1000.0)
    return [_backoff_s for _ in range(max(0, int(max_attempts) - 1))]


def _build_egress_failure_result(probe_msg: str, probe_url: str,
                                 *, sandbox_id: str = "",
                                 ctx: "dict | None" = None) -> dict:
    import re as _re_eg
    from src.domains.runtime.engine.payload_guard import redact as _redact
    _ctx = ctx if isinstance(ctx, dict) else {}
    candidate_index = _ctx.get("candidate_index", 0)
    probe_meta = _ctx.get("probe_meta")
    probe_kind = str(_ctx.get("probe_kind") or "")
    _raw = str(probe_msg or "")
    _meta = probe_meta if isinstance(probe_meta, dict) else {}
    _endpoint = _probe_endpoint_display(probe_url) if probe_url else _probe_endpoint_display("")
    _detail = _probe_redact_text(_raw, probe_url)[:800]
    if _meta:
        _attempts = (int(_meta.get("attempts"))
                     if _meta.get("attempts") is not None else 1)
        _curl_rc = _meta.get("curl_rc")
        _http_status = _meta.get("http_status")
        _error_type = str(_meta.get("error_type") or "")
        _elapsed_ms = int(_meta.get("elapsed_ms") or 0)
        _budget_ms = _meta.get("budget_ms")
        _budget_exhausted = bool(_meta.get("budget_exhausted"))
    else:
        _rcm = _re_eg.search(r"\brc=(\d+)\b", _raw)
        _hm = _re_eg.search(r"\bHTTP (\d{3})\b", _raw)
        _atm = _re_eg.search(r"\battempts=(\d+)\b", _raw)
        _ems = _re_eg.search(r"\belapsed_ms=(\d+)\b", _raw)
        _etm = _re_eg.search(r"\berror_type=([A-Za-z0-9_]+)\b", _raw)
        _attempts = int(_atm.group(1)) if _atm else 1
        _code = _hm.group(1) if _hm else ""
        _curl_rc = int(_rcm.group(1)) if _rcm else None
        _http_status = int(_code) if _code and _code != "000" else None
        _error_type = (_etm.group(1) if _etm else _probe_error_type(
            _code, str(_curl_rc) if _curl_rc is not None else "", _raw))
        _elapsed_ms = int(_ems.group(1)) if _ems else 0
        _budget_ms = None
        _budget_exhausted = False
    _diag = {
        "error_code": "EGRESS_BLOCKED",
        "message": _detail,
        "candidate_index": int(candidate_index or 0),
        "candidate": _endpoint,
        "endpoint": _endpoint,
        "error_kind": str(probe_kind or ""),
        "error_type": _error_type or "curl_error",
        "curl_rc": int(_curl_rc) if _curl_rc is not None else None,
        "http_status": int(_http_status) if _http_status is not None else None,
        "attempts": _attempts,
        "retries": max(0, _attempts - 1),
        "elapsed_ms": _elapsed_ms,
        "budget_ms": int(_budget_ms) if _budget_ms is not None else None,
        "budget_exhausted": _budget_exhausted,
        "synthetic": True,
    }
    _frame = {
        "frame_type": "error",
        "error_code": "EGRESS_BLOCKED",
        "error_type": "EgressBlocked",
        "phase": "workspace",
        "message": f"egress_blocked: {_detail}",
        "error_source": "worker_probe",
        "error_kind": "egress_blocked",
        "synthetic": False,
    }
    return {
        "_error": "egress_blocked",
        "detail": _detail,
        "sandbox_id": str(sandbox_id or ""),
        "_error_code": "EGRESS_BLOCKED",
        "error_frames": [_frame],
        "diagnostics": [_diag],
    }


async def _probe_sandbox_egress(sandbox, srv_env: dict,
                                deadline: "float | None" = None
                                ) -> "tuple[bool, str, str, str]":
    """建箱后出网探针，返回 (可达, 说明, URL, 分类)。

    单次 5xx/429/超时/连接重置是业务 API 抖动，重试退避即可恢复；代理 403/407 是
    沙箱 egress 策略拒绝，重试无意义，直接判不可达。重试共享一个总预算，
    预算耗尽即停手并如实失败。
    """
    import re as _re_probe
    from src.domains.runtime.engine.payload_guard import redact as _redact
    base = ((srv_env or {}).get("GRAPE_SERVER_URL") or "").rstrip("/")
    probe_url = base + "/api/health" if base else ""
    run_cmd = getattr(sandbox, "run_command", None)
    if not probe_url or not callable(run_cmd):
        meta = {"error_type": "probe_exception", "attempts": 1,
                "elapsed_ms": 0, "budget_exhausted": False}
        return _EgressProbeResult(
            False, "sandbox run_command unavailable", probe_url, "unavailable", meta)
    try:
        _pt = max(3, int(os.environ.get("CLOUD_WORKER_SANDBOX_PROBE_TIMEOUT", "60") or 60))
    except Exception:
        _pt = 60
    _attempts = _sandbox_probe_attempts()
    _backoff_ms = _sandbox_probe_backoff_ms()
    import shlex as _shlex_probe
    try:
        _ct = max(1, min(_pt, int(os.environ.get(
            "CLOUD_WORKER_SANDBOX_PROBE_CONNECT_TIMEOUT", "8") or 8)))
    except Exception:
        _ct = min(8, _pt)
    _probe_url_q = _shlex_probe.quote(probe_url)
    _endpoint = _probe_endpoint_display(probe_url)
    _started = time.monotonic()
    _budget_end = (deadline if deadline is not None
                   else _started + _egress_probe_budget_seconds())
    _budget_total = max(0.0, _budget_end - _started)

    def _attempt(cmd, timeout):
        probe = run_cmd(cmd, timeout=timeout)
        if hasattr(probe, "wait") and callable(getattr(probe, "wait")):
            _r = probe.wait()
            return getattr(_r, "stdout", "") or ""
        if isinstance(probe, tuple) and len(probe) >= 2:
            return str(probe[1] or "")
        return str(probe)

    _backoff_total = 0
    _last_error = ""
    _status_text = "refused/timeout"
    _last_rc = "?"
    _last_code = ""
    _attempts_done = 0
    _budget_exhausted = False
    _last_out = ""
    for _i in range(1, _attempts + 1):
        _remaining = _budget_end - time.monotonic()
        if _remaining <= 0:
            _budget_exhausted = True
            break
        _eff_pt = max(1, min(_pt, int(_remaining)))
        _eff_ct = max(1, min(_ct, _eff_pt))
        _probe_cmd = (
            f"curl -skS --connect-timeout {_eff_ct} -m {_eff_pt} -o /dev/null "
            f"-w 'http_code=%{{http_code}}' {_probe_url_q} 2>&1; echo \" rc=$?\"")
        _attempts_done = _i
        _last_error = ""
        _wait_timeout = _remaining
        try:
            out = await asyncio.to_thread(_attempt, _probe_cmd, _wait_timeout)
        except Exception as _pe:  # noqa: BLE001 - 探针自身失败也算不可达
            out = ""
            _last_error = _probe_redact_text(str(_pe), probe_url)
        _text = (out or "").strip()
        _last_out = _text
        m = _re_probe.search(r"http_code=(\d{3})", _text) or _re_probe.search(r"(\d{3})", _text)
        _rcm = (_re_probe.search(r"\brc=(\d+)\b", _text)
                or _re_probe.search(r"curl_exit=(\d+)", _text))
        _code = m.group(1) if m else ""
        if _rcm:
            _last_rc = _rcm.group(1)
        _last_code = _code
        _rc = int(_last_rc) if _last_rc.isdigit() else None
        _status_text = (f"HTTP {_code}" if _code
                        else (_last_error or "refused/timeout"))
        _etype = _probe_error_type(_code, _last_rc, _text)
        _elapsed_ms = int(max(0.0, (time.monotonic() - _started) * 1000))
        _meta = {
            "endpoint": _endpoint,
            "candidate": _endpoint,
            "error_type": ("ok" if _code.startswith(("2", "3")) else _etype),
            "curl_rc": _rc,
            "http_status": (int(_code) if _code and _code != "000" else None),
            "attempts": _i,
            "elapsed_ms": _elapsed_ms,
            "budget_ms": int(_budget_total * 1000),
            "budget_exhausted": False,
        }
        if _code.startswith(("2", "3")):
            return _EgressProbeResult(
                True, (f"HTTP {_code} (attempts={_i}, "
                       f"backoff_total_ms={_backoff_total}, "
                       f"probe_url={_endpoint})"), probe_url, "ok", _meta)
        if _code in ("403", "407"):
            return _EgressProbeResult(
                False, (f"egress 策略拒绝: HTTP {_code} (attempts={_i}, "
                        f"probe_url={_endpoint})"), probe_url, "policy_denied", _meta)
        _retryable = (not _code or _code == "000" or _code.startswith("5")
                      or _code in ("408", "425", "429")
                      or _rc not in (0, None))
        if not _retryable:
            return _EgressProbeResult(
                False, (f"grape API 不可达: {_status_text} (attempts={_i}, "
                        f"curl rc={_last_rc}, probe_url={_endpoint})"),
                probe_url, "http_error", _meta)
        if _i >= _attempts:
            break
        _remaining_ms = int(max(0.0, (_budget_end - time.monotonic()) * 1000))
        _wait_ms = min(_backoff_ms * (2 ** (_i - 1)), _remaining_ms)
        if _budget_end - time.monotonic() - _wait_ms / 1000.0 <= 0:
            _budget_exhausted = True
            break
        _backoff_total += _wait_ms
        if _wait_ms:
            _jittered_ms = random.uniform(0.0, _wait_ms)
            await asyncio.sleep(_jittered_ms / 1000.0)
    _tail = (_probe_redact_text(_last_out[-160:], probe_url)
             if _last_out else "")
    _elapsed_ms = int(max(0.0, (time.monotonic() - _started) * 1000))
    _budget_suffix = (f" budget_ms={int(_budget_total * 1000)} budget_exhausted=true"
                      if _budget_exhausted else "")
    _msg = (f"grape API 不可达: {_status_text} "
            f"(attempts={_attempts_done}, "
            f"backoff_total_ms={_backoff_total}, curl rc={_last_rc}, "
            f"endpoint={_endpoint} error_type={_probe_error_type(_last_code, _last_rc, _last_out)} "
            f"elapsed_ms={_elapsed_ms}{_budget_suffix}) {_tail}").strip()
    _meta = {
        "endpoint": _endpoint,
        "candidate": _endpoint,
        "error_type": _probe_error_type(_last_code, _last_rc, _last_out),
        "curl_rc": int(_last_rc) if _last_rc.isdigit() else None,
        "http_status": (int(_last_code) if _last_code.isdigit() and _last_code != "000"
                        else None),
        "attempts": _attempts_done,
        "elapsed_ms": _elapsed_ms,
        "budget_ms": int(_budget_total * 1000),
        "budget_exhausted": _budget_exhausted,
    }
    return _EgressProbeResult(False, _msg, probe_url, "transient", _meta)

PROBE_CACHE_TTL_DEFAULT = 86400
_PROBE_CACHE_SCHEMA = 2


def _probe_cache_entry(engines: list, probed_at: str) -> dict:
    return {
        "engines": [e.get("engine") for e in engines],
        "probed_at": probed_at,
        "ok": True,
        "schema": _PROBE_CACHE_SCHEMA,
    }


def _probe_cache_entry_hit(entry) -> bool:
    if not isinstance(entry, dict) or not entry.get("ok"):
        return False
    engines = entry.get("engines")
    if not isinstance(engines, list):
        return False
    if engines:
        return True
    # Empty results are only trusted when written by the current probe schema;
    # legacy ok=true, engines=[] entries were false-empty results and must be
    # re-probed instead of masking missing engines.
    return entry.get("schema") == _PROBE_CACHE_SCHEMA


def _probe_cache_ttl() -> int:
    try:
        return max(1, int(os.environ.get("PROBE_CACHE_TTL", str(PROBE_CACHE_TTL_DEFAULT))))
    except Exception:
        return PROBE_CACHE_TTL_DEFAULT


def _current_worker_version() -> str:
    try:
        from src.domains.runtime.engine.agent import _read_local_worker_version
        from src.kernel.worker_package import normalize_worker_version
        return normalize_worker_version(_read_local_worker_version() or "")
    except Exception as _ve:
        log.warning(f"[engine-probe] worker version read failed: {_ve}")
        return ""


def _probe_cache_write_version(cur_version: str) -> str:
    if cur_version:
        return cur_version
    try:
        with open(_probe_state_json_path(), "r", encoding="utf-8") as f:
            _old = json.load(f) or {}
        if isinstance(_old, dict):
            return str(_old.get("worker_version") or "").strip()
    except Exception:
        pass
    return ""


def _load_probe_cache(cur_version: str) -> tuple[dict, str, int]:
    import datetime as _dt

    try:
        with open(_probe_state_json_path(), "r", encoding="utf-8") as f:
            _raw = json.load(f) or {}
    except FileNotFoundError:
        return {}, "", 0
    except Exception as _e:
        log.warning(f"[engine-probe] probe-cache unreadable, treating as empty: {_e}")
        return {}, "", 0

    _templates = (_raw.get("templates") or {}) if isinstance(_raw, dict) else {}
    if not _templates:
        return {}, "", 0

    _cached_ver = str((_raw.get("worker_version") or "")).strip() if isinstance(_raw, dict) else ""
    if not _cached_ver:
        return {}, "worker_version (missing)", 0
    if not cur_version:
        log.warning("[engine-probe] worker.version 读取为空——缓存版本键无法比对，"
                    "本次沿用缓存（不作废，避免每次重启全量重探）")
    elif _cached_ver != cur_version:
        return {}, f"worker_version old={_cached_ver} new={cur_version}", 0

    _ttl = _probe_cache_ttl()
    _now = _dt.datetime.now(_dt.timezone.utc)
    _kept: dict = {}
    _pruned = 0
    for _tid, _entry in _templates.items():
        _pa = str((_entry or {}).get("probed_at") or "")
        if _pa:
            try:
                _padt = _dt.datetime.fromisoformat(_pa)
                if _padt.tzinfo is None:
                    _padt = _padt.replace(tzinfo=_dt.timezone.utc)
                if (_now - _padt).total_seconds() > _ttl:
                    _pruned += 1
                    continue
            except Exception:
                _pruned += 1
                continue
        else:
            _pruned += 1
            continue
        _kept[_tid] = _entry
    if _pruned:
        log.info(f"[engine-probe] probe-cache TTL({_ttl}s): dropped {_pruned} expired "
                 f"template entr(y/ies), {len(_kept)} kept")
    return _kept, "", _pruned


def _prepare_artifacts(provider_configs: dict) -> None:
    from src.domains.runtime.agents.sandbox.backends import get_adapter
    for _pid, _cfg in provider_configs.items():
        _platform = _cfg.get("platform", "")
        if not _platform:
            continue
        adapter = get_adapter(_platform)
        if not adapter:
            continue
        from src.domains.runtime.agents.sandbox.backends.api import cert_artifact_key
        adapter.prepare_artifacts(_cfg, _ssl_cert_dir(), cert_artifact_key(_pid, _cfg))


def _write_provider_configs_cache(configs: dict) -> None:
    try:
        import json as _json
        from src.kernel.crypto import encrypt as _encrypt
        _safe = {}
        for _prov, _cfg in configs.items():
            _safe_cfg = dict(_cfg)
            _api_key = _safe_cfg.get("api_key", "")
            if _api_key:
                try:
                    _safe_cfg["api_key"] = _encrypt(_api_key)
                except Exception as _e:
                    log.warning(f"provider configs cache encrypt failed for {_prov}: {_e}")
                    _safe_cfg["api_key"] = ""
            _safe[_prov] = _safe_cfg
        os.makedirs(os.path.dirname(_provider_configs_cache_path()), exist_ok=True)
        old_umask = os.umask(0o077)
        try:
            with open(_provider_configs_cache_path(), "w", encoding="utf-8") as f:
                _json.dump(_safe, f)
            os.chmod(_provider_configs_cache_path(), 0o600)
        finally:
            os.umask(old_umask)
    except Exception as e:
        log.warning(f"provider configs cache write failed: {e}")


def _read_whoami_cache() -> dict:
    try:
        import json as _json
        with open(_whoami_json_path(), "r", encoding="utf-8") as f:
            return _json.load(f) or {}
    except Exception:
        return {}


def _write_whoami_cache(data: dict) -> None:
    try:
        import json as _json
        _p = _whoami_json_path()
        import os as _os
        _os.makedirs(_os.path.dirname(_p), exist_ok=True)
        _safe = {k: data.get(k, "") for k in
                 ("credential_id", "name", "cred_type", "platform", "scope", "credential_uid")}
        with open(_p, "w", encoding="utf-8") as f:
            _json.dump(_safe, f, ensure_ascii=False, indent=1)
        _os.chmod(_p, 0o600)
    except Exception as e:
        log.warning(f"[whoami] cache write failed: {e}")


async def _whoami_follow_and_guard(client) -> None:
    try:
        fresh = await client.whoami()
    except RuntimeError as _we:
        if "401" in str(_we) or "403" in str(_we) or "revoked" in str(_we).lower():
            raise
        return
    if not fresh.get("credential_id"):
        return
    cached = _read_whoami_cache()
    if cached.get("credential_id") and cached.get("name") and cached.get("name") != fresh.get("name"):
        log.info(f"credential renamed: {cached['name']} -> {fresh.get('name')} (auto-follow, dir/service unchanged)")
    _write_whoami_cache(fresh)


def _read_provider_configs_cache() -> dict:
    try:
        import json as _json
        from src.kernel.crypto import decrypt as _decrypt
        with open(_provider_configs_cache_path(), "r", encoding="utf-8") as f:
            _raw = _json.load(f)
        _result = {}
        for _prov, _cfg in _raw.items():
            _cfg_dec = dict(_cfg)
            _api_key_enc = _cfg_dec.get("api_key", "")
            if _api_key_enc:
                try:
                    _cfg_dec["api_key"] = _decrypt(_api_key_enc)
                except Exception as _e:
                    log.warning(f"provider configs cache decrypt failed for {_prov}: {_e}")
                    _cfg_dec["api_key"] = ""
            try:
                _pid = int(_prov)
            except (ValueError, TypeError):
                _pid = _prov
            _result[_pid] = _cfg_dec
        return _result
    except Exception:
        return {}


async def _fetch_provider_configs(client) -> dict:
    global _provider_configs
    try:
        configs = await client.get_provider_configs()
        if configs:
            _provider_configs = configs
            _prepare_artifacts(configs)
            _write_provider_configs_cache(configs)
            return configs
    except Exception as e:
        log.warning(f"provider configs fetch failed: {e}")
    if _provider_configs:
        log.info("provider configs: using in-memory cache (fetch failed)")
        return _provider_configs
    _cached = _read_provider_configs_cache()
    if _cached:
        _provider_configs = _cached
        log.info("provider configs: using disk cache (fetch failed, no memory cache)")
        return _cached
    log.warning("provider configs: no cache available, providers will fallback to local config files")
    return {}


async def _refresh_provider_configs(client):
    global _provider_configs
    try:
        new_configs = await client.get_provider_configs()
        if new_configs and new_configs != _provider_configs:
            _provider_configs = new_configs
            _prepare_artifacts(new_configs)
            _write_provider_configs_cache(new_configs)
            try:
                from src.domains.runtime.agents.sandbox import sandbox_manager as _sm
                _sm.set_provider_configs(new_configs)
                _sm.invalidate_provider_cache()
            except Exception:
                pass
            log.info(f"provider configs refreshed: {list(new_configs.keys())}")
    except Exception as e:
        log.warning(f"provider configs refresh failed: {e}, using cached configs")



_engine_model_snapshot: dict = {}


def _remember_engine_model(engine_type: str, model: str) -> None:
    _et = (engine_type or "").strip().lower()
    _m = (model or "").strip()
    if _et and _m:
        _engine_model_snapshot[_et] = _m


def _template_model(engine_type: str) -> str:
    _et = (engine_type or "").strip().lower()
    return _engine_model_snapshot.get(_et, "")


def _ri_template_name(task: dict) -> str:
    try:
        import json as _j
        _ri_raw = (task or {}).get("runtime_info") or "{}"
        _ri = _j.loads(_ri_raw) if isinstance(_ri_raw, str) else (_ri_raw or {})
        return _ri.get("template_name", "") or ""
    except Exception:
        return ""


class _CloudUsageReporter:

    def __init__(self, client, task_id: str, engine: str, cwd: str = "",
                 session_id: str = "", task_model: str = "", warn=None):
        self.client = client
        self.task_id = task_id or ""
        self.engine = (engine or "").strip().lower()
        self.task_model = (task_model or "").strip()
        self.warn = warn
        self.export_failures: list = []
        self._sent_keys: set = set()
        self._collector = None
        try:
            from src.domains.runtime.engine.usage_collect import UsageCollector
            self._collector = UsageCollector(self.engine, cwd=cwd, session_id=session_id,
                                            cloud=True)
            self._collector.start()
        except Exception as e:
            self._collector = None
            log.warning(f"[usage] collector init failed task={self.task_id} engine={self.engine}: {e}")

    def feed(self, evt_type: str, data) -> dict | None:
        if self._collector is None:
            return None
        try:
            return self._collector.feed(evt_type, data)
        except Exception as e:
            log.warning(f"[usage] feed failed task={self.task_id}: {e}")
            return None

    def payload(self, rec: dict) -> dict:
        from src.domains.runtime.engine.agent import _usage_payload
        from src.domains.runtime.engine.usage_collect import model_unknown
        payload = _usage_payload(rec, self.engine)
        if (not payload.get("model") or payload.get("model") == model_unknown()) and self.task_model:
            payload["model"] = self.task_model
        return payload

    @staticmethod
    def _key(payload: dict) -> tuple:
        try:
            turn = int(payload.get("turn") or 0)
        except (TypeError, ValueError):
            turn = 0
        return (payload.get("source") or "", payload.get("model") or "", turn)

    async def report(self, rec: dict) -> bool:
        payload = self.payload(rec)
        try:
            await self.client.report_usage(self.task_id, payload)
        except Exception as e:
            log.warning(f"[usage] report failed task={self.task_id} key={self._key(payload)}: {e}")
            return False
        self._sent_keys.add(self._key(payload))
        return True

    async def feed_and_report(self, evt_type: str, data) -> bool:
        rec = self.feed(evt_type, data)
        if rec is None:
            return False
        return await self.report(rec)

    async def export_ledgers(self, sandbox) -> int:
        if self._collector is None or sandbox is None:
            return 0
        try:
            get_home = getattr(sandbox, "get_home", None)
            if callable(get_home):
                _home = await asyncio.to_thread(get_home)
                self._collector.sandbox_home = str(_home or "").strip()
        except Exception as e:
            log.warning(f"[usage] sandbox home resolve failed task={self.task_id}: {e}")
        exported = 0
        for spec in self._collector.ledger_export_specs():
            path = spec.get("remote_path") or ""
            name = spec.get("local_name") or ""
            if not path or not name:
                continue
            try:
                blob = await asyncio.to_thread(sandbox.read_file_bytes, path)
            except Exception as e:
                msg = f"ledger export failed mode={spec.get('mode')} path={path}: {e}"
                self.export_failures.append(msg)
                log.warning(f"[usage] {msg} task={self.task_id}")
                await self._warn(f"[usage] {msg} task={self.task_id}")
                continue
            if not blob:
                log.info(f"[usage] ledger absent/empty task={self.task_id} path={path}")
                continue
            if self._collector.accept_exported(name, blob):
                exported += 1
        return exported

    async def _warn(self, detail: str) -> None:
        if not self.warn:
            return
        try:
            await self.warn("usage_ledger_export_fail", detail)
        except Exception:
            pass

    async def drain(self, session_id: str = "") -> int:
        if self._collector is None:
            return 0
        try:
            recs = self._collector.finish(session_id=session_id)
        except Exception as e:
            log.warning(f"[usage] drain collect failed task={self.task_id}: {e}")
            return 0
        sent = 0
        for rec in recs:
            payload = self.payload(rec)
            if self._key(payload) in self._sent_keys:
                continue
            if await self.report(rec):
                sent += 1
        if sent:
            log.info(f"[usage] drain sent {sent} record(s) task={self.task_id} engine={self.engine}")
        return sent


LLM_CRED_ENV_ERROR_RETRIES = max(0, int(os.environ.get("CLOUD_WORKER_LLM_CRED_RETRIES", "2")))
_LLM_CRED_RETRY_BACKOFF_SECONDS = tuple(
    float(x) for x in os.environ.get(
        "CLOUD_WORKER_LLM_CRED_BACKOFF_SECONDS", "2.0,4.0").split(",") if x.strip())


def _is_global_llm_source_violation(task_env: dict) -> bool:
    return (str(task_env.get("llm_scope") or "").lower() == "global"
            and str(task_env.get("llm_cred_source") or "") != "system")


async def _get_task_env_with_retry(client, tid: str, _log, _extras=None):
    def _diag_line(te: dict, attempt: int) -> str:
        return (f"source={te.get('llm_cred_source', '')} task={tid} "
                f"stage={te.get('llm_cred_stage', '')} "
                f"cause={te.get('llm_cred_cause', '')} attempt={attempt}")

    async def _fetch():
        _fn = getattr(client, "get_task_env_full_with_extra", None)
        if _fn is None:
            return await client.get_task_env_full(tid), False, {}
        return await _fn(tid)

    attempts = 1
    diag_lines = []
    task_env, _inc, _plain = await _fetch()
    while (task_env.get("llm_cred_missing")
           and task_env.get("llm_cred_source") == "env_error"
           and attempts <= LLM_CRED_ENV_ERROR_RETRIES):
        diag_lines.append(_diag_line(task_env, attempts))
        await _log("llm_cred_missing",
                   f"retrying credential injection ({attempts}/{LLM_CRED_ENV_ERROR_RETRIES}): "
                   f"{diag_lines[-1]}")
        _backoff = _LLM_CRED_RETRY_BACKOFF_SECONDS[
            min(attempts - 1, len(_LLM_CRED_RETRY_BACKOFF_SECONDS) - 1)]
        await asyncio.sleep(_backoff)
        attempts += 1
        task_env, _inc, _plain = await _fetch()
    if task_env.get("llm_cred_missing"):
        diag_lines.append(_diag_line(task_env, attempts))
    if _extras is not None:
        _extras["env_extra_included"] = bool(_inc)
        _extras["env_extra_plain"] = _plain if isinstance(_plain, dict) else {}
    return task_env, attempts, diag_lines


def _resolve_max_exec_seconds(policy: dict | None, task_timeout: int) -> int:
    max_exec = int(task_timeout)
    if policy:
        raw_total = policy.get("total_budget")
        if raw_total is not None:
            try:
                max_exec = int(round(float(raw_total)))
            except (TypeError, ValueError):
                max_exec = int(task_timeout)
    if max_exec < int(task_timeout):
        max_exec = int(task_timeout)
    return max_exec


def _cap_max_exec_by_remaining_budget(max_exec_seconds: int,
                                      remaining_budget) -> int:
    try:
        remaining = int(float(remaining_budget))
    except (TypeError, ValueError):
        return int(max_exec_seconds)
    return max(1, min(int(max_exec_seconds), remaining))


def _task_cloud_platform(task):
    _platform = str((task or {}).get("sandbox_provider") or "").strip()
    if _platform:
        return _platform
    _ri = (task or {}).get("runtime_info")
    if isinstance(_ri, str):
        try:
            import json as _json
            _ri = _json.loads(_ri)
        except Exception as _e:
            log.debug(f"task runtime_info not JSON, platform probe fallback: {_e}")
            _ri = {}
    if isinstance(_ri, dict):
        from src.domains.runtime.public import runtime_info_platform
        _platform = runtime_info_platform(_ri)
        if _platform:
            return _platform
        _pid = _ri.get("provider_id")
        if _pid is not None:
            for _key in (_pid, int(_pid) if str(_pid).isdigit() else None):
                if _key is not None and _key in _provider_configs:
                    return str((_provider_configs.get(_key) or {}).get("platform") or "").strip()
    return ""


def _provider_materializes_repo(platform: str) -> bool:
    if not platform or not platform.isidentifier():
        return False
    try:
        from src.domains.runtime.agents.sandbox.backends import get_adapter_unfiltered
        adapter = get_adapter_unfiltered(platform)
        return bool(adapter is not None and getattr(adapter, "materializes_repo", False))
    except Exception as _e:
        log.warning(f"sandbox provider capability lookup failed for {platform}: {_e}")
        return False


def _degrade_delivery_head_check_for_no_worktree(task, env):
    from src.domains.runtime.engine import repogit as _rg

    if _provider_materializes_repo(_task_cloud_platform(task)):
        return None
    if (env.get(_rg.DELIVERY_HEAD_CHECK_ENV) or "").strip():
        return None
    head_sha = (env.get("GRAPE_REVIEW_HEAD_SHA") or "").strip()
    env[_rg.DELIVERY_HEAD_CHECK_ENV] = _rg.DELIVERY_HEAD_CHECK_DEGRADED_NO_WORKTREE
    env.setdefault(_rg.DELIVERY_ALTERNATIVE_KIND_ENV, _rg.DELIVERY_ALT_API_ONLY)
    return head_sha


def _delivery_head_check_degrade_line(head_sha: str) -> str:
    from src.domains.runtime.engine import repogit as _rg
    return (f"{_rg.DELIVERY_HEAD_CHECK_DEGRADED_NO_WORKTREE} "
            f"kind={_rg.DELIVERY_ALT_API_ONLY} head={head_sha or '-'} "
            f"reason={_rg.DELIVERY_REASON_NO_WORKTREE}")


def _warn_if_report_rejected(result, sandbox_id: str) -> None:
    if isinstance(result, dict) and result.get("applied") is False:
        log.warning(f"sandbox-status: renewal rejected for {sandbox_id or '-'}: "
                    f"ledger state={result.get('state') or '-'}")


def _sanitize_env_repo_full_name(env: dict, repo_key: str) -> str:
    if not isinstance(env, dict):
        return ""
    current = str(env.get("REPO_FULL_NAME") or "").strip()
    if not current:
        return current
    from src.kernel.repo_key import sanitize_injected_repo_full_name
    env["REPO_FULL_NAME"] = sanitize_injected_repo_full_name(
        current, repo_key, source="cloud_worker")
    return env["REPO_FULL_NAME"]


from src.kernel.env_values import env_flag_on as _broker_env_flag_on


def _merge_snapshot_env(fresh: dict, snapshot: dict) -> dict:
    merged = dict(snapshot)
    merged.update(fresh)
    return merged


async def _cloud_execute_task(client, task, engine_name: str = ""):
    import time as _time
    from src.domains.runtime.engine.agent import backend_for_engine
    from src.domains.runtime.agents.executor import get_backend

    tid = task.get("id", "")
    _task_started_mono = _time.monotonic()
    _engine_tag = f"|engine:{engine_name}" if engine_name else ""

    _task_gone = asyncio.Event()
    _GONE_RESULT = {"_error": "task terminated by server (410)", "terminated_by_server": True}

    async def _report_messages(msgs) -> bool:
        try:
            _r = await client.report_messages(tid, msgs)
        except Exception:
            return True
        if _r is None:
            log.warning(f"task {tid} report_messages returned None (task terminated?), "
                        f"aborting cloud execution")
            _task_gone.set()
            return False
        return True

    async def _log(stage: str, detail: str = "", journal_detail: str = ""):
        msg = f"[cloud_worker]{_engine_tag} {stage}"
        if detail:
            msg += f": {detail}"
        journal_msg = msg if not journal_detail else f"{msg} ({journal_detail})"
        log.info(journal_msg)
        if _task_gone.is_set():
            return
        await _report_messages([{
            "type": "error" if stage in ("sandbox_fail", "engine_fail", "task_abort") else "log",
            "data": msg,
        }])

    await _log("claim", f"task={tid} repo={task.get('repo_key') or ''} issue={task.get('issue_id') or ''} pool_agent_type={task.get('pool_agent_type', '<MISSING>')}")

    _env_extra_meta: dict = {}
    task_env, _cred_attempts, _cred_diag = await _get_task_env_with_retry(client, tid, _log, _env_extra_meta)
    _env_extra_included = bool(_env_extra_meta.get("env_extra_included"))
    _env_extra_plain = _env_extra_meta.get("env_extra_plain") or {}

    if task_env.get("llm_cred_missing"):
        _hint = task_env.get("llm_cred_hint") or "缺少 LLM 凭据，请在对应设置的 LLM 凭据区配置后重试"
        _err_code = task_env.get("error_code") or ""
        _diag = (f"source={task_env.get('llm_cred_source', '')} task={tid} "
                 f"stage={task_env.get('llm_cred_stage', '')} "
                 f"cause={task_env.get('llm_cred_cause', '')} attempts={_cred_attempts}")
        if task_env.get("env_error"):
            await _log("env_assembly_error",
                       f"error_code={_err_code} stage={task_env.get('env_assembly_stage', '')} "
                       f"task={tid} attempts={_cred_attempts}")
        await _log("llm_cred_missing", _diag)
        for _line in _cred_diag:
            await _log("llm_cred_missing", f"attempt-diag {_line}")
        _mode = "system" if task_env.get("llm_cred_source") == "system" else "user"
        _blocked = ""
        try:
            from src.domains.runtime import public as _rt_public
            _blocked = _rt_public.mark_task_llm_blocked(
                tid, reason=str(_err_code or "no_user_credential").lower() or "no_user_credential",
                message=_hint, hint=_hint,
                source=str(task_env.get("llm_cred_source") or ""),
                engine_type=str(task.get("engine_type") or task.get("engine") or ""),
                mode=_mode)
        except Exception as _be:
            log.warning(f"llm_cred_missing: mark blocked failed task={tid}: {_be}")
        _rq_ok = False
        try:
            _rq = await client.requeue(tid, force=True,
                                       run_token=str(task.get("started_at") or ""),
                                       queue_wait="llm_not_configured")
            _rq_ok = isinstance(_rq, dict) and bool(_rq.get("recycled"))
        except Exception as _re:
            log.warning(f"llm_cred_missing: requeue error task={tid}: {_re}")
        if _rq_ok:
            await _log("llm_gate", f"queued reason={_err_code or 'no_user_credential'} "
                                   f"blocked={_blocked or 'failed'}")
            return {"_error": _hint, "_skip_terminal": True, "_requeued": True,
                    "_infra": True, "sandbox_id": ""}
        try:
            await client.fail(tid, _hint, error_code=_err_code)
        except Exception as _fe:
            log.warning(f"llm_cred_missing: report fail error: {_fe}")
        return {"_error": _hint}

    env = {}
    env["GRAPE_TASK_ID"] = tid or ""
    env["DEVOPS_EVENT_TYPE"] = task.get("event_type") or ""
    env["REPO_FULL_NAME"] = task.get("repo_key") or ""
    if _broker_env_flag_on(task_env.get("GRAPE_LLM_BROKER_ENABLED")):
        env["GRAPE_LLM_BROKER_ENABLED"] = "1"
    _is_chat = (task.get("event_type") or "") == "chat" or (task.get("agent_type") or "") == "chat"
    if _is_chat:
        if task_env.get("USER_GITCODE_TOKEN"):
            env["USER_GITCODE_TOKEN"] = task_env["USER_GITCODE_TOKEN"]
    else:
        _bot_tok = task.get("repo_gitcode_token") or ""
        _bot_key = "BOT_GITCODE_TOKEN"
        try:
            from src.domains.runtime.vcs.clone_endpoint import bot_token_env_name

            _bot_key = bot_token_env_name(task.get("repo_key") or "")
        except Exception as _be:
            log.warning(f"bot token env name derive failed: {_be}")
        if not _bot_tok:
            log.warning(
                f"cloud_worker: 任务 {task.get('id') or task.get('tid') or '-'} 无可用的"
                f"仓库 bot 凭据（repo_key={task.get('repo_key') or '-'}，键={_bot_key}）"
                f"——沙箱内 git push/PR 将不可用，请检查派发侧凭据注入")
        env[_bot_key] = _bot_tok
        if _bot_key != "BOT_GITCODE_TOKEN":
            env.setdefault("BOT_GITCODE_TOKEN", _bot_tok)

    _claim_env_extra_error = str(task.get("env_extra_error") or "")
    _env_extra = task.get("env_extra") or ""
    _snapshot_ok = True
    _snapshot_status = ""
    from src.domains.runtime.engine.env_extra_security import use_api_env_snapshot
    _api_snap, _use_api_snap = use_api_env_snapshot(_env_extra_included, _env_extra_plain)
    if _use_api_snap:
        env = _merge_snapshot_env(env, _api_snap)
        task["env_extra"] = dict(_api_snap)
        task.pop("env_extra_error", None)
    elif _claim_env_extra_error and not _env_extra:
        _snapshot_ok = False
        _snapshot_status = f"claim:{_claim_env_extra_error}"
    elif _env_extra:
        try:
            from src.domains.runtime.engine.env_extra_security import resolve_env_extra_snapshot
            _local_env, _snapshot_ok, _snapshot_status = resolve_env_extra_snapshot(
                _env_extra, task_id=str(task.get("id") or ""), credential_id=task.get("credential_id"))
            if _snapshot_ok:
                env = _merge_snapshot_env(env, _local_env)
        except Exception as _se:
            _snapshot_ok = False
            _snapshot_status = f"resolve_error:{type(_se).__name__}"
    if (_env_extra or _claim_env_extra_error) and not _snapshot_ok:
        _why = (f"claim 出口解密失败（env_extra_error={_claim_env_extra_error}）"
                if _claim_env_extra_error else "本地解密失败")
        _snap_msg = (f"任务 env 无法获取：/env 未返回可用的 env_extra_plain，且{_why}"
                     f"（status={_snapshot_status or 'unknown'}）。"
                     f"请升级服务端到返回 env_extra_plain 的版本，或检查 claim/worker 侧凭据密钥"
                     f"（credential_keys）；task={tid}")
        await _log("env_snapshot_unavailable", _snap_msg)
        try:
            await client.fail(tid, _snap_msg, error_code="ENV_SNAPSHOT_UNAVAILABLE")
        except Exception:
            pass
        return {"_error": _snap_msg}

    try:
        _sanitize_env_repo_full_name(env, task.get("repo_key") or "")
    except Exception as _rke:
        log.warning(f"cloud_worker: repo identity sanitize skipped: {_rke}")

    _head_sha_5398 = _degrade_delivery_head_check_for_no_worktree(task, env)
    if _head_sha_5398 is not None:
        await _log("delivery_head_check",
                   _delivery_head_check_degrade_line(_head_sha_5398))

    if task_env.get("_LLM_API_KEY"):
        if _is_global_llm_source_violation(task_env):
            _msg = "全局 CloudWorker 只允许使用系统 LLM 凭据，已拒绝非 system 来源的 key"
            await _log("llm_cred_violation",
                       f"scope=global source={task_env.get('llm_cred_source', '')} task={tid}")
            try:
                await client.fail(tid, _msg, error_code="LLM_GLOBAL_CRED_VIOLATION")
            except Exception as _fe:
                log.warning(f"global llm guard: report fail error: {_fe}")
            return {"_error": _msg}
        env["_LLM_PROVIDER"] = task_env.get("_LLM_PROVIDER", "")
        env["_LLM_API_KEY"] = task_env.get("_LLM_API_KEY", "")
        env["_LLM_BASE_URL"] = task_env.get("_LLM_BASE_URL", "")
        env["_LLM_MODEL"] = task_env.get("_LLM_MODEL", "")

    if task.get("skill_obs_url"):
        env["SKILL_OBS_URL"] = task["skill_obs_url"]
    _apply_task_skill_obs_candidates(env, task)


    _cw_server = (os.environ.get("CLOUD_WORKER_SERVER_URL", "")
                  or os.environ.get("RUNTIME_SERVER_URL", ""))
    _cw_sandbox_server = os.environ.get("CLOUD_WORKER_SANDBOX_SERVER_URL", "")
    _task_server = task.get("server_url") or ""
    _effective = _cw_sandbox_server or _cw_server or _task_server
    if _effective and _task_server and _effective != _task_server:
        log.info(f"cloud_worker: 回连基址以 worker 配置为准 {_task_server} -> {_effective}")
    from src.kernel.prompt_builder import (
        ensure_task_business_base_env as _ensure_biz_env,
        is_task_business_base_degraded as _is_biz_degraded,
        recover_degraded_business_base as _recover_biz,
    )
    if _is_biz_degraded(env) and _effective:
        _recovered = _recover_biz(env, _effective)
        if _recovered:
            await _log("server_url_recovered",
                       f"degraded business base recovered on worker egress: {_recovered}")
            log.info(f"{_engine_tag}degraded business base recovered -> {_recovered}")
    # degraded 时不拿 worker 地址回填，确保执行侧真正 fail-closed。
    _svc_ok, _svc_msg = _ensure_biz_env(env, fallback=_effective, where="cloud_worker")
    if not _svc_ok:
        _code = "SERVER_URL_DEGRADED" if _is_biz_degraded(env) else "SERVER_URL_MISSING"
        await _log("server_url_missing", _svc_msg)
        try:
            await client.fail(tid, _svc_msg, error_code=_code)
        except Exception as _fe:
            log.warning(f"server_url_missing: report fail error: {_fe}")
        return {"_error": _svc_msg}

    from src.domains.runtime.agents.sandbox.token import is_ticket as _is_ticket
    if env.get("_LLM_BASE_URL"):
        from src.domains.runtime.agents.sandbox.llm_broker import rebase_broker_url as _rebase
        if _is_ticket(str(env.get("_LLM_API_KEY") or "")):
            env["_LLM_BASE_URL"] = _rebase(env["_LLM_BASE_URL"], _effective)

    from src.domains.runtime.agents.sandbox.sandbox_context import build_context as _build_ctx
    _ctx = _build_ctx(task)
    _provider_id = _ctx.provider_id
    if _provider_id:
        _max_sandboxes = _provider_configs.get(_provider_id, {}).get("max_sandboxes", 10)
        try:
            _throttle = await client.get_provider_active_sandboxes(_provider_id, task_id=tid)
            _active = _throttle.get("active_count", 0)
            from src.domains.runtime.engine.sandbox_setup_retry import (
                build_metric_line, precheck_effective_max, precheck_should_queue)
            _max = precheck_effective_max(_throttle.get("max_sandboxes", _max_sandboxes))
            if precheck_should_queue(_active, _max):
                await _log("throttle", f"provider_id={_provider_id} active={_active} max={_max}")
                from src.domains.runtime.engine.sandbox_queue import (
                    QUEUE_REASON as _QUEUE_REASON, queue_attempt_of as _queue_attempt_of)
                await _log("sandbox_setup_metric", build_metric_line(
                    "sandbox_setup_precheck_queued", "provider_capacity",
                    _ctx.sandbox_provider or "", task_id=tid,
                    attempt=_queue_attempt_of(task)))
                _rq = await client.requeue(tid, force=True,
                                          run_token=str(task.get("started_at") or ""),
                                          queue_wait=_QUEUE_REASON)
                _requeued = isinstance(_rq, dict) and bool(_rq.get("recycled"))
                if _requeued:
                    return {"_error": "throttled: provider capacity full "
                                      f"(provider_id={_provider_id} active={_active}/{_max})",
                            "_skip_terminal": True, "_requeued": True, "_infra": True,
                            "_sandbox_metric": {"active_count": _active, "max_sandboxes": _max},
                            "sandbox_id": ""}
                log.warning(f"{_engine_tag}precheck requeue rejected "
                            f"(provider_id={_provider_id} active={_active}/{_max}) — "
                            f"continue fail-open: create sandbox and let setup error "
                            f"surface with reason")
        except Exception as _te:
            log.warning(f"throttle check failed for provider_id={_provider_id}: {_te}")

    from src.domains.runtime.engine.worker_services import create_worker_services
    _services = create_worker_services(client=client, is_local=False)
    _broker_enabled_flag = _broker_env_flag_on(env.get("GRAPE_LLM_BROKER_ENABLED"))
    _key_form = (env.get("_LLM_API_KEY") or "")
    if _broker_enabled_flag:
        if _key_form and not _is_ticket(_key_form):
            log.error(f"{_engine_tag}llm broker server flag on but raw key received task={tid} "
                      "— worker side defense: refuse to build sandbox (fail-closed)")
            return {"_error": "llm broker server flag present but raw LLM key received (fail-closed)",
                    "_skip_terminal": False,
                    "sandbox_id": ""}

    _broker_shape = "proxy" if _broker_enabled_flag else "direct"
    _llm_url = env.get("_LLM_BASE_URL", "") if _broker_enabled_flag else ""
    await _log("llm_broker", f"url={_broker_shape}",
               journal_detail=f"url={_llm_url or 'direct'}")

    _llm_env = {k: v for k, v in env.items() if k.startswith("_LLM_")}
    _server_env = {"GRAPE_SERVER_URL": env["GRAPE_SERVER_URL"]} if env.get("GRAPE_SERVER_URL") else None

    _main_loop = asyncio.get_running_loop()

    def _http_state_reporter(*, state, sandbox_id="", issue_id="", repo_key="",
                             provider="", provider_id=0, agent_installed=None,
                             _task_id=None, **_kwargs):
        from src.domains.runtime.agents.sandbox.backends.api import coerce_provider_id
        _obs_gen = 0
        _obs_worker = ""
        try:
            from src.domains.runtime.agents.sandbox.ledger import get_ledger, owner_tag
            _obs_worker = owner_tag()
            _rec = (get_ledger().get(sandbox_id=sandbox_id) if sandbox_id else None) or {}
            _obs_gen = int(_rec.get("generation") or 0)
        except Exception as _le:
            log.debug(f"[probe-state] ledger read failed, obs fields default: {_le}")
        try:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is None and _main_loop and not _main_loop.is_closed():
                future = asyncio.run_coroutine_threadsafe(
                    client.report_sandbox_status(
                        tid,
                        issue_id=issue_id,
                        repo_key=repo_key,
                        sandbox_id=sandbox_id,
                        state=state,
                        provider=provider,
                        provider_id=coerce_provider_id(provider_id),
                        agent_installed=agent_installed or 0,
                        generation=_obs_gen, worker_id=_obs_worker,
                        desired_state=state,
                    ),
                    _main_loop,
                )
                def _on_future_done(f):
                    try:
                        _warn_if_report_rejected(f.result(), sandbox_id)
                    except Exception as e:
                        log.warning(f"http_state_reporter (threadsafe) failed: {e}")
                future.add_done_callback(_on_future_done)
                return
            task_obj = loop.create_task(
                client.report_sandbox_status(
                    _task_id or tid,
                    issue_id=issue_id,
                    repo_key=repo_key,
                    sandbox_id=sandbox_id,
                    state=state,
                    provider=provider,
                    provider_id=coerce_provider_id(provider_id),
                    agent_installed=agent_installed or 0,
                    generation=_obs_gen, worker_id=_obs_worker,
                    desired_state=state,
                )
            )
            _pending_state_reports.add(task_obj)
            task_obj.add_done_callback(_pending_state_reports.discard)
            def _on_done(t):
                if t.exception():
                    log.warning(f"http_state_reporter failed: {t.exception()}")
                else:
                    _warn_if_report_rejected(t.result(), sandbox_id)
            task_obj.add_done_callback(_on_done)
        except Exception as e:
            log.warning(f"http_state_reporter: {e}")

    if getattr(_ctx, "clone_identity_error", "") and getattr(_ctx, "repo_url", ""):
        _cu_msg = f"credential_clone_username: {_ctx.clone_identity_error}"
        try:
            from src.domains.runtime.vcs.token_error import extract_http_status_from_exc
            from src.domains.mgmt.public import record_repo_credential_failure_any
            _cu_status = extract_http_status_from_exc(RuntimeError(_ctx.clone_identity_error))
            if _cu_status in (401, 403):
                record_repo_credential_failure_any(getattr(_ctx, "repo_key", ""), _cu_status)
        except Exception as _cu_re:
            log.warning(f"clone username credential reflow skipped: {_cu_re}")
        log.error(f"{_engine_tag}clone username unresolved, refusing to create sandbox: "
                  f"{_ctx.clone_identity_error}")
        await _log("clone_username_unresolved", _cu_msg[:400])
        return {"_error": _cu_msg, "_error_code": "credential_username_mismatch",
                "_started": False, "detail": _ctx.clone_identity_error[:400]}

    _bootstrap_t0 = time.monotonic()
    from src.domains.runtime.agents.sandbox import sandbox_manager
    try:
        from src.domains.runtime.agents.sandbox.alert import (
            AlertEngine, wrap_streaming_audit,
        )
        if getattr(sandbox_manager, "_alert_engine", None) is None:
            sandbox_manager._alert_engine = AlertEngine()
        sandbox_manager._audit = wrap_streaming_audit(sandbox_manager._audit)
    except Exception as _re:
        log.warning(f"{_engine_tag}alert engine fallback wiring failed: {_re}")
    _sandbox = None
    try:
        await _log("sandbox_prepare", f"provider={_ctx.sandbox_provider or 'bwrap'} template={_ctx.template_id}")
        import asyncio as _aio
        def _sync_prepare(_env_override=None):
            _sb = sandbox_manager.prepare(
                exec_backend=engine_name, cwd="", ctx=_ctx,
                state_reporter=_http_state_reporter, llm_env=_llm_env,
                server_env=(_env_override or _server_env),
            )
            if hasattr(_sb, '_repo_url') and _ctx.repo_url:
                _sb._repo_url = _ctx.repo_url
                _sb._bot_token = _ctx.bot_token
                _sb._work_branch = _ctx.work_branch
                if hasattr(_sb, "_clone_username"):
                    setattr(_sb, "_clone_username", getattr(_ctx, "clone_username", "") or "")
                log.info(f"{_engine_tag}repo info set from ctx: repo_url={_ctx.repo_url[:50]} "
                         f"bot_token={'yes' if _ctx.bot_token else 'no'} "
                         f"clone_user={getattr(_ctx, 'clone_username', '') or '-'}")
            else:
                log.warning(f"{_engine_tag}repo info NOT set: hasattr_repo_url={hasattr(_sb, '_repo_url')} ctx_repo_url={_ctx.repo_url[:50] if _ctx.repo_url else '(empty)'}")
            _sb.__enter__()
            return _sb
        _srv_cands = _sandbox_server_candidates(_ctx.provider_id, task)
        _try_limit = max(1, min(len(_srv_cands) or 1,
                                _env_int("CLOUD_WORKER_SANDBOX_SERVER_TRY",
                                         len(_srv_cands) or 1)))
        _winner = ""
        _probe_msg = ""
        _probe_url = ""
        _probe_budget = _EgressProbeBudget(_egress_probe_budget_seconds())
        for _ci, _cand in enumerate((_srv_cands or [""])[:_try_limit]):
            _env_try = {"GRAPE_SERVER_URL": _cand} if _cand else _server_env
            if _ci:
                _cand_display = _probe_endpoint_display(_cand) if _cand else "(none)"
                await _log("sandbox_retry", f"candidate={_ci}:{_cand_display}")
            _sandbox = await _aio.to_thread(_sync_prepare, _env_try)
            await _log("sandbox_created",
                       f"sandbox_id={getattr(_sandbox, 'sandbox_id', '') or ''} candidate={_ci}")
            if not _env_try:
                break
            # 所有候选共享同一份探测总预算，只累计实际探测耗时，建箱准备耗时不计入。
            _probe_started = time.monotonic()
            _probe_res = await _probe_sandbox_egress(
                _sandbox, _env_try, deadline=_probe_budget.deadline())
            _probe_budget.account(_probe_started)
            _probe_ok, _probe_msg, _probe_url, _probe_kind = _probe_res
            _probe_meta = getattr(_probe_res, "meta", None) or {}
            if _probe_ok:
                _winner = _cand
                break
            _probe_url_display = _probe_endpoint_display(_probe_url)
            await _log("egress_blocked",
                       f"candidate={_ci}:{_probe_url_display} "
                       f"kind={_probe_kind} detail={_probe_msg[:300]}")
            log.error(f"{_engine_tag}egress reachability check FAILED "
                      f"(candidate {_ci}, kind={_probe_kind}): {_probe_msg}")
            _egress_sid = getattr(_sandbox, '_sandbox_id', '') or ''
            try:
                await _aio.to_thread(_sandbox.kill)
            except Exception as _ke:
                log.warning(f"{_engine_tag}egress_blocked kill failed: {_ke}")
            if _egress_sid:
                _egress_attempts = _probe_meta.get('attempts') or 1
                _egress_report = (f"egress_blocked: error_type={_probe_meta.get('error_type') or 'curl_error'} "
                                  f"candidate={_probe_url_display} "
                                  f"attempts={_egress_attempts} "
                                  f"retries={max(0, int(_egress_attempts) - 1)} "
                                  f"elapsed_ms={_probe_meta.get('elapsed_ms') or 0}")[:300]
                try:
                    await asyncio.shield(client.report_sandbox_status(
                        tid,
                        issue_id=task.get("issue_id", ""),
                        repo_key=task.get("repo_key", ""),
                        sandbox_id=_egress_sid,
                        state="killed",
                        provider=_ctx.sandbox_provider or "",
                        provider_id=_ctx.provider_id or 0,
                        error=_egress_report,
                    ))
                except (Exception, asyncio.CancelledError) as _re:
                    log.warning(f"{_engine_tag}egress_blocked state report failed: {_re}")
            if _ci + 1 >= _try_limit:
                _egress_res = _build_egress_failure_result(
                    _probe_msg, _probe_url, sandbox_id=_egress_sid,
                    ctx={"candidate_index": _ci, "probe_meta": _probe_meta,
                         "probe_kind": _probe_kind})
                return {"_error": "egress_blocked", "detail": _egress_res["detail"],
                        "sandbox_id": _egress_sid,
                        "_error_code": _egress_res["_error_code"],
                        "error_frames": _egress_res["error_frames"],
                        "diagnostics": _egress_res["diagnostics"]}
            _sandbox = None
        if _winner:
            _write_sandbox_server_cache(_ctx.provider_id, _winner)
            _normalize_service_base_env_to_winner(env, _winner)
        _sandbox_id = getattr(_sandbox, '_sandbox_id', '') or ''
        if _sandbox_id:
            try:
                await client.report_sandbox_status(
                    tid,
                    issue_id=task.get("issue_id", ""),
                    repo_key=task.get("repo_key", ""),
                    sandbox_id=_sandbox_id,
                    state="running",
                    provider=_ctx.sandbox_provider or "",
                    agent_installed=1,
                    template_id=_ctx.template_id or "",
                    template_name=_ri_template_name(task),
                    engine_type=_ctx.engine_type or "",
                    provider_id=_ctx.provider_id or 0,
                )
            except Exception as _se:
                log.warning(f"{_engine_tag}state report running failed: {_se}")

    except Exception as e:
        from src.domains.runtime.engine.sandbox_setup_retry import (
            METRIC_LOG_TAG, REASON_PROVIDER_TEMPLATE, build_metric_line,
            classify_setup_error, format_setup_error, max_retries, retries_used,
        )
        _cls = classify_setup_error(e)
        _setup_reason = _cls["reason"]
        _retryable = bool(_cls["retryable"])
        _attempts_used = retries_used(task)
        _exhausted = _retryable and _attempts_used >= max_retries()
        _err_text = format_setup_error(e, _setup_reason, retry_exhausted=_exhausted)
        log.error(f"{_engine_tag}sandbox setup failed: {e} "
                  f"(reason={_setup_reason}, retryable={_retryable}, "
                  f"attempt={_attempts_used + 1}/{max_retries() + 1})")
        await _log("sandbox_fail", f"err={e} reason={_setup_reason} retryable={_retryable}")
        await _log("sandbox_setup_metric", build_metric_line(
            "sandbox_setup_failed", _setup_reason, _ctx.sandbox_provider or "",
            attempt=_attempts_used + 1, task_id=tid))
        log.info(f"{METRIC_LOG_TAG} sandbox_setup_failed{{reason={_setup_reason},"
                 f"provider={_ctx.sandbox_provider or ''},attempt={_attempts_used + 1}}} task={tid}")
        _fail_sandbox_id = getattr(_sandbox, '_sandbox_id', '') or '' if _sandbox else ''
        _setup_kill_error = _probe_redact_text(_err_text)[:300]
        if _fail_sandbox_id:
            try:
                await asyncio.to_thread(_sandbox.kill)
            except Exception:
                pass
            try:
                await asyncio.shield(client.report_sandbox_status(
                    tid,
                    issue_id=task.get("issue_id", ""),
                    repo_key=task.get("repo_key", ""),
                    sandbox_id=_fail_sandbox_id,
                    state="killed",
                    provider=_ctx.sandbox_provider or "",
                    error=_setup_kill_error,
                ))
            except (Exception, asyncio.CancelledError):
                pass
        if _setup_reason != REASON_PROVIDER_TEMPLATE:
            try:
                await asyncio.shield(client.report_sandbox_status(
                    tid,
                    issue_id=task.get("issue_id", ""),
                    repo_key=task.get("repo_key", ""),
                    sandbox_id=_fail_sandbox_id or f"setup-{tid}",
                    state="setup_failed",
                    provider=_ctx.sandbox_provider or "",
                    agent_installed=0,
                    template_id=_ctx.template_id or "",
                    template_name=_ri_template_name(task),
                    engine_type=_ctx.engine_type or "",
                    provider_id=_ctx.provider_id or 0,
                    error=_err_text,
                ))
            except (Exception, asyncio.CancelledError):
                pass
        try:
            await _services.revoke_proxy_token(tid)
        except Exception:
            pass
        return {"_error": _err_text, "_setup_reason": _setup_reason, "_retryable": _retryable}

    _result = None
    await _log("exec_start", f"engine={engine_name}")
    _heartbeat_stop = asyncio.Event()
    _task_cancelled = asyncio.Event()

    async def _heartbeat_loop():
        from src.domains.runtime.engine.client import TASK_NOT_FOUND
        while not _heartbeat_stop.is_set():
            try:
                await asyncio.wait_for(_heartbeat_stop.wait(), timeout=120)
            except asyncio.TimeoutError:
                pass
            if _heartbeat_stop.is_set():
                break
            try:
                await client.report_progress(tid, summary=f"[heartbeat] engine={engine_name} executing")
            except Exception:
                pass
            try:
                _state = await client.get_task_state(tid)
                if _state in ("cancelled", TASK_NOT_FOUND):
                    log.warning(f"{_engine_tag}task {_state} on server, breaking execution loop (state={_state})")
                    _task_cancelled.set()
                    _heartbeat_stop.set()
                    break
            except Exception:
                pass

    _heartbeat_task = asyncio.create_task(_heartbeat_loop())

    _usage_reporter: "_CloudUsageReporter | None" = None
    _usage_session_id = task.get("runtime_session_id") or ""

    async def _drain_usage():
        if _usage_reporter is None:
            return
        try:
            await _usage_reporter.export_ledgers(_sandbox)
        except Exception as _xe:
            log.warning(f"{_engine_tag}usage ledger export failed: {_xe}")
        try:
            await _usage_reporter.drain(session_id=_usage_session_id)
        except Exception as _de:
            log.warning(f"{_engine_tag}usage drain failed: {_de}")

    try:
        prompt = task.get("prompt") or ""
        cwd = task.get("cwd") or ""
        session_id = task.get("runtime_session_id") or ""

        _cli = await asyncio.to_thread(probe_sandbox_cli, _sandbox)
        if _cli.get("status") == "missing":
            _cli_msg = (
                "runtime CLI 'grape' not found in cloud sandbox "
                f"(agent={task.get('agent_type') or '-'}); every command in the bound "
                "skill runs through it — not blocking: the agent may install/download "
                "`grape` following the skill guidance (Issue #7052).")
            await _log("cli_dependency_missing", _cli_msg)
        elif _cli.get("status") == "stale":
            log.warning(
                f"{_engine_tag}runtime CLI in sandbox {_cli.get('version') or 'unknown'} "
                f"below intercept floor {_cli.get('floor') or '?'} (task={tid}): "
                f"{_cli.get('detail') or ''}")
        elif _cli.get("status") == "unknown":
            log.warning(f"{_engine_tag}runtime CLI probe unavailable or version unverifiable "
                        f"in sandbox (task={tid}): {_cli.get('detail') or 'no run_cmd'}")
        elif _cli.get("version"):
            log.info(f"{_engine_tag}runtime CLI in sandbox: {_cli.get('binary')} "
                     f"{_cli.get('version')} (task={tid})")

        from src.domains.runtime.agents.materializer import DefaultMaterializer, CloudSandboxSink, SkillMaterializeError
        _sink = CloudSandboxSink(_sandbox)
        _materializer = DefaultMaterializer(
            sink=_sink,
            env=env,
            progress=_log,
            client=client,
            tid=tid,
            log_tag=_engine_tag,
        )
        try:
            prompt = await _materializer.materialize(task, prompt)
        except SkillMaterializeError as e:
            _failure = _build_skill_materialize_failure_result(e)
            _code = _failure["_error_code"]
            _detail = _failure["diagnostics"][0]["message"]
            task["_skill_materialize"] = {
                "status": "failed",
                "error_code": _code,
                "detail": _detail,
            }
            await _log("skill_fail", f"err={_detail} code={_code}")
            return merge_skill_materialize_status(_failure, task)
        finally:
            _repo_state = await _cloud_repo_state(_sandbox)
            try:
                await _log("bootstrap", _bootstrap_log_detail(
                    elapsed_ms=(time.monotonic() - _bootstrap_t0) * 1000,
                    repo_state=_repo_state,
                    repo_dir=getattr(_sandbox, "repo_dir", "") or "",
                    asset_root=getattr(_sandbox, "asset_dir", "") or "",
                ))
            except Exception as _ble:
                log.warning(f"{_engine_tag}bootstrap log failed: {_ble}")

        _policy = None
        try:
            from src.domains.runtime.engine import timeout_policy as _tp
            _policy = _tp.apply_policy_env(env, task=task)
        except Exception:
            _policy = None
        if _policy is None:
            try:
                from src.domains.runtime.engine.agent import _AGENT_SILENT_TIMEOUTS
                _cw_silent = _AGENT_SILENT_TIMEOUTS.get((task.get("agent_type") or "").lower())
                if _cw_silent:
                    env.setdefault("AGENT_SILENT_WINDOW", str(_cw_silent))
                    env.setdefault("HERMES_SILENT_TIMEOUT", str(_cw_silent))
            except Exception:
                pass

        backend_name = _ctx.engine_type or backend_for_engine(engine_name)
        if not backend_name:
            await _log("fail", f"unknown engine type: engine_type={_ctx.engine_type} engine_name={engine_name}")
            return {"_error": f"unknown engine type: {_ctx.engine_type or engine_name}"}

        try:
            backend = get_backend(backend_name)
        except Exception as e:
            await _log("fail", f"get_backend failed: backend_name={backend_name} err={e}")
            return {"_error": f"unknown backend: {backend_name}"}

        _task_timeout = int(round(_policy["task_timeout"])) if _policy else int(
            os.environ.get("RUNTIME_TASK_TIMEOUT", "3600"))
        _max_exec_seconds = _resolve_max_exec_seconds(_policy, _task_timeout)
        if _policy and _policy.get("total_budget") is not None:
            try:
                _remaining_budget = (float(_policy["total_budget"])
                                     - (_time.monotonic() - _task_started_mono))
                _max_exec_seconds = _cap_max_exec_by_remaining_budget(
                    _max_exec_seconds, _remaining_budget)
            except (TypeError, ValueError):
                pass

        _usage_reporter = _CloudUsageReporter(
            client, tid, backend_name, cwd=cwd, session_id=session_id,
            task_model=task_env.get("_LLM_MODEL") or "", warn=_log,
        )
        _remember_engine_model(backend_name, task_env.get("_LLM_MODEL") or "")

        from src.domains.runtime.agents.executor import dispatch_execution_async
        from src.domains.runtime.engine.checkpoint import record_activity as _record_activity
        _text_buf = []
        _buf_type = None
        _buf_opened_at = 0.0
        async for evt_type, data in dispatch_execution_async(
            _sandbox, backend, prompt, cwd, env,
            session_id=session_id,
            label=_engine_tag,
            max_exec_seconds=_max_exec_seconds,
        ):
            try:
                _record_activity(tid, phase=str(evt_type or ""))
            except Exception:
                pass
            _sandbox_ref = None
            _observe = getattr(_sandbox, "observe_stream_event", None) if _sandbox is not None else None
            if callable(_observe):
                _sandbox_ref = _sandbox
                try:
                    _observe(evt_type, data)
                except Exception as _sse:
                    log.warning(f"{_engine_tag}sandbox stream security observe failed: {_sse}")
                if getattr(_sandbox_ref, "security_tripped", False):
                    try:
                        await _services.revoke_proxy_token(tid)
                    except Exception as _sre:
                        log.warning(f"{_engine_tag}security trip revoke failed: {_sre}")
                    await _log("security_tripped", f"task={tid}")
                    _result = {"_error": "security circuit breaker tripped",
                               "security_tripped": True}
                    break
            if _task_cancelled.is_set():
                _result = {"_error": "cancelled", "cancelled": True}
                break
            if _task_gone.is_set():
                _result = dict(_GONE_RESULT)
                break
            if _usage_reporter is not None and evt_type in ("usage", "step_finish"):
                await _usage_reporter.feed_and_report(evt_type, data)
            if evt_type == "done":
                _result = data
                if isinstance(data, dict) and data.get("oc_session_id"):
                    _usage_session_id = data.get("oc_session_id") or _usage_session_id
                if _text_buf:
                    await _report_messages([{"type": _buf_type or "text", "data": "".join(_text_buf)}])
                    _text_buf.clear()
                    _buf_opened_at = 0.0
                await _log("exec_done", f"result_keys={list(data.keys()) if isinstance(data, dict) else type(data).__name__}")
                break
            if evt_type == "error":
                _result = _build_error_frame_result(data)
                if _text_buf:
                    await _report_messages([{"type": _buf_type or "text", "data": "".join(_text_buf)}])
                    _text_buf.clear()
                    _buf_opened_at = 0.0
                if _result.get("_error_frame_empty"):
                    _inc_error_frame_empty(
                        backend_name or engine_name, _result.get("_error_code"))
                    await _log(
                        "exec_error_empty",
                        f"raw_type={type(data).__name__} raw={_result.get('_raw_frame')} "
                        f"sandbox_id={getattr(_sandbox, '_sandbox_id', '') or ''} "
                        f"task={tid} error_code={_result.get('_error_code')}")
                else:
                    await _log("exec_error", f"err={_result.get('_error')}")
                break
            if evt_type in ("text", "reasoning"):
                if _buf_type and _buf_type != evt_type:
                    if not await _report_messages([{"type": _buf_type, "data": "".join(_text_buf)}]):
                        _result = dict(_GONE_RESULT)
                        break
                    _text_buf.clear()
                    _buf_opened_at = 0.0
                if not _text_buf:
                    _buf_opened_at = time.monotonic()
                _buf_type = evt_type
                _text_buf.append(data)
                if _merged_buffer_due(_buf_opened_at, time.monotonic()):
                    if not await _report_messages([{"type": _buf_type, "data": "".join(_text_buf)}]):
                        _result = dict(_GONE_RESULT)
                        break
                    _text_buf.clear()
                    _buf_opened_at = 0.0
                continue
            if evt_type == "step_finish":
                if not await _report_messages([{"type": evt_type, "data": data}]):
                    _result = dict(_GONE_RESULT)
                    break
                continue
            if _text_buf:
                _merged = "".join(_text_buf)
                _flush_type = _buf_type or "text"
                _text_buf.clear()
                _buf_type = None
                _buf_opened_at = 0.0
                if not await _report_messages([{"type": _flush_type, "data": _merged}]):
                    _result = dict(_GONE_RESULT)
                    break
            _fwd_msg = _forward_event_message(evt_type, data)
            if _fwd_msg is not None:
                if not await _report_messages([_fwd_msg]):
                    _result = dict(_GONE_RESULT)
                    break

    except Exception as e:
        log.error(f"{_engine_tag}execution failed: {e}")
        await _log("exec_fail", f"err={e}")
        _result = {"_error": str(e)}
    finally:
        import asyncio as _aio
        _heartbeat_stop.set()
        _heartbeat_task.cancel()
        try:
            await _aio.wait_for(_heartbeat_task, timeout=3)
        except (Exception, _aio.CancelledError, _aio.TimeoutError):
            pass
        _exc_info = sys.exc_info()
        try:
            await _aio.wait_for(_aio.shield(_drain_usage()), timeout=60)
        except (Exception, _aio.CancelledError, _aio.TimeoutError):
            pass
        if _sandbox is not None:
            _sandbox_id_to_kill = getattr(_sandbox, '_sandbox_id', '') or ''
            if _sandbox_id_to_kill:
                _kill_ok = False
                for _kill_attempt in range(3):
                    try:
                        _kill_ret = await _aio.to_thread(_sandbox.kill)
                        if _kill_ret is False:
                            raise RuntimeError("sandbox kill returned False")
                        _kill_ok = True
                        log.info(f"{_engine_tag}sandbox killed: {_sandbox_id_to_kill} attempt={_kill_attempt+1}")
                        break
                    except Exception as _ke:
                        _ke_str = str(_ke).lower()
                        if "not found" in _ke_str or "404" in _ke_str or "does not exist" in _ke_str:
                            _kill_ok = True
                            log.info(f"{_engine_tag}sandbox already gone: {_sandbox_id_to_kill}")
                            break
                        log.warning(f"{_engine_tag}sandbox kill attempt={_kill_attempt+1} failed: {_ke}")
                        try:
                            import asyncio as _aio
                            await _aio.shield(_aio.sleep(2 ** _kill_attempt))
                        except (Exception, _aio.CancelledError):
                            break
                if not _kill_ok:
                    log.error(f"{_engine_tag}sandbox kill failed 3x, handing over to sweep loop: "
                              f"{_sandbox_id_to_kill}")
                    try:
                        from src.domains.runtime.agents.sandbox.ledger import get_ledger
                        _lg = get_ledger()
                        if _lg is not None:
                            _lg.bump_kill_attempts(
                                _sandbox_id_to_kill,
                                "worker kill failed 3x (handed to sweep loop)")
                    except Exception as _lge:
                        log.warning(f"{_engine_tag}ledger handover failed: {_lge}")
                    try:
                        await _aio.shield(client.report_sandbox_status(
                            tid,
                            issue_id=task.get("issue_id", ""),
                            repo_key=task.get("repo_key", ""),
                            sandbox_id=_sandbox_id_to_kill,
                            state="kill_failed",
                            provider=_ctx.sandbox_provider or "",
                            provider_id=_ctx.provider_id or 0,
                            error="kill failed 3x, handed to sweep loop",
                        ))
                    except (Exception, _aio.CancelledError):
                        pass
                else:
                    try:
                        from src.domains.runtime.agents.sandbox.ledger import get_ledger
                        _lg_ok = get_ledger()
                        if _lg_ok is not None:
                            _lg_ok.set_state(_sandbox_id_to_kill, "killed")
                    except Exception:
                        pass
                    try:
                        await _aio.shield(client.report_sandbox_status(
                            tid,
                            issue_id=task.get("issue_id", ""),
                            repo_key=task.get("repo_key", ""),
                            sandbox_id=_sandbox_id_to_kill,
                            state="killed",
                            provider=_ctx.sandbox_provider or "",
                            error=_sandbox_status_error_summary(_result),
                        ))
                    except (Exception, _aio.CancelledError):
                        pass
            else:
                try:
                    await _aio.to_thread(_sandbox.kill)
                except Exception as e:
                    log.warning(f"{_engine_tag}sandbox kill failed: {e}")
            try:
                await _aio.to_thread(_sandbox.__exit__, *_exc_info)
            except Exception as e:
                log.warning(f"{_engine_tag}sandbox __exit__ failed: {e}")
        try:
            await _aio.shield(_services.revoke_proxy_token(tid))
        except (Exception, _aio.CancelledError):
            pass

    if _result_is_error(_result):
        await _log("fail", f"error={_result.get('_error') or _result.get('_raw_frame')}")
    else:
        await _log("complete", f"task={tid}")

    _sandbox_id_used = getattr(_sandbox, '_sandbox_id', '') or '' if _sandbox else ''
    if _result and isinstance(_result, dict):
        _result["sandbox_id"] = _sandbox_id_used
    else:
        _result = {"_error": "no done event", "sandbox_id": _sandbox_id_used}
    try:
        from src.domains.runtime.engine.llm_error_frame import apply_upstream_llm_error
        _result = apply_upstream_llm_error(_result)
    except Exception as _ufe:
        log.warning(f"{_engine_tag}llm error-frame detect failed task={tid}: {_ufe}")
    return merge_skill_materialize_status(_result, task)


def merge_skill_materialize_status(result, task):
    if not isinstance(result, dict):
        return result
    _mat = (task or {}).get("_skill_materialize") if isinstance(task, dict) else None
    if not isinstance(_mat, dict) or not _mat.get("status"):
        return result
    result.setdefault("skill_materialize_status", str(_mat.get("status") or ""))
    result.setdefault("skill_materialize", _mat)
    return result


async def _refresh_templates(client, config, runtime_ids=None):
    from src.domains.runtime.engine.client import CredentialRevokedError as _CRE
    from src.domains.runtime.engine.agent import (
        _note_credential_invalid, _note_gateway_403, _reset_gateway_403_retry,
        _register_http_status, _register_rejection_kind,
    )
    _refresh_interval = float(config.get("refresh_base_interval", 60) or 60)
    try:
        templates = await client.get_templates()
        if not templates:
            if templates is None:
                return None, set(), None
            return {}, set(), []

        new_runtimes = _expand_templates(templates)

        if not hasattr(_refresh_templates, "_last_runtimes") or not _refresh_templates._last_runtimes:
            try:
                _existing = await client.get_cloud_runtimes()
                if _existing:
                    _refresh_templates._last_runtimes = _existing
                    _refresh_templates._last_hash = ""
            except Exception:
                pass

        _sorted_runtimes = sorted(new_runtimes, key=lambda r: r.get("name", ""))
        _new_hash = hashlib.md5(json.dumps(_sorted_runtimes, sort_keys=True).encode()).hexdigest()
        if _new_hash == getattr(_refresh_templates, "_last_hash", ""):
            _reset_gateway_403_retry(client)
            return {}, set(), getattr(_refresh_templates, "_last_runtimes", []) or []

        _old_runtimes = getattr(_refresh_templates, "_last_runtimes", [])
        _new_names = {r["name"] for r in new_runtimes}
        _old_names = {r["name"] for r in _old_runtimes}

        _old_by_name = {r["name"]: r for r in _old_runtimes}
        _changed = [r for r in new_runtimes
                    if r["name"] not in _old_by_name
                    or r["runtime_info"] != _old_by_name[r["name"]]["runtime_info"]
                    or r.get("model", "") != _old_by_name[r["name"]].get("model", "")]
        _deleted = _old_names - _new_names

        _forced_backfill = (runtime_ids is not None and not runtime_ids and bool(new_runtimes))
        if _forced_backfill:
            _changed = list(new_runtimes)
            log.info(f"template refresh: forced re-register to backfill rids "
                     f"(worker restarted with empty runtime_ids, {len(_changed)} entries)")

        from src.domains.runtime.engine import os_adapter as _os_adapter
        device = config.get("device_name") or _os_adapter.hostname()

        async def _refresh_register(payload, *, label: str):
            ids, _ = await client.register(payload, device_name=device,
                                          cli_version="cloud-worker-1.0", provider="")
            status, text = _register_http_status(client)
            kind = _register_rejection_kind(status, text)
            if kind == "credential_rejected":
                reason = f"{status} credential rejected ({label})"
                _note_credential_invalid(client, device, payload, reason=reason)
                raise _CRE(reason)
            if kind == "gateway_403":
                _note_gateway_403(client, now=time.monotonic(),
                                  reregister_interval=_refresh_interval,
                                  error_text=text)
                return None
            return ids

        _new_rid_by_name: dict[str, int] = {}
        if _changed:
            _ids = await _refresh_register(_changed, label="template refresh")
            if _ids is None:
                return None, set(), None
            log.info(f"template refresh: {len(_changed)} runtimes updated")
            _added_names = {r["name"] for r in _changed} - (_old_names if not _forced_backfill else set())
            from src.domains.runtime.engine.agent import _register_partial_ids
            from src.domains.runtime.engine.runtime_id_guard import parse_runtime_id
            _partial = _register_partial_ids(client)
            if _partial:
                _detail = getattr(client, "last_register_detail", None)
                _rid_by_name = {}
                for _d in (_detail if isinstance(_detail, (list, tuple)) else []):
                    if not isinstance(_d, dict):
                        continue
                    _rid = parse_runtime_id(_d.get("id"))
                    _nm = str(_d.get("name") or "").strip().lower()
                    if _nm and _rid is not None:
                        _rid_by_name[_nm] = _rid
                _added_lc = {str(n).strip().lower() for n in _added_names}
                for r in _changed:
                    _nm = str(r["name"]).strip().lower()
                    if _nm in _added_lc and _nm in _rid_by_name:
                        _new_rid_by_name[r["name"]] = _rid_by_name[_nm]
                log.warning(f"template refresh: register reply carried invalid runtime id(s) "
                            f"{_partial}; mapped new rids by name and will re-register to "
                            f"backfill the rest")
            else:
                for r, rid in zip(_changed, _ids or []):
                    if r["name"] in _added_names:
                        _new_rid_by_name[r["name"]] = rid

        if _deleted:
            _offline_runtimes = [{"name": n, "version": "", "healthy": False,
                                   "installed": False, "cli_path": "",
                                   "provider": "", "runtime_type": "cloud",
                                   "runtime_info": "{}"} for n in _deleted]
            if await _refresh_register(_offline_runtimes, label="template refresh") is None:
                return None, set(), None
            log.info(f"template deleted: {len(_deleted)} runtimes set offline: {_deleted}")

        _refresh_templates._last_runtimes = new_runtimes
        _refresh_templates._last_hash = _new_hash
        _reset_gateway_403_retry(client)
        return _new_rid_by_name, _deleted, new_runtimes
    except _CRE:
        raise
    except Exception as e:
        log.warning(f"_refresh_templates failed: {e}")
        return None, set(), None


_ACTIVE_TASK_IDS: set = set()
_SWEEP_RETRY_AFTER: dict = {}
_SWEEP_RETRY_AFTER_MAX = max(1, int(os.environ.get("CLOUD_WORKER_SWEEP_BACKOFF_MAX_ENTRIES", "1000")))


def _put_sweep_backoff(sandbox_id: str, retry_at: float, now: float) -> None:
    if sandbox_id:
        _SWEEP_RETRY_AFTER[sandbox_id] = retry_at
    if len(_SWEEP_RETRY_AFTER) <= _SWEEP_RETRY_AFTER_MAX:
        return
    for _sid, _at in [kv for kv in _SWEEP_RETRY_AFTER.items() if kv[1] <= now]:
        _SWEEP_RETRY_AFTER.pop(_sid, None)
    _overflow = len(_SWEEP_RETRY_AFTER) - _SWEEP_RETRY_AFTER_MAX
    if _overflow <= 0:
        return
    for _sid, _at in sorted(_SWEEP_RETRY_AFTER.items(), key=lambda kv: kv[1])[:_overflow]:
        _SWEEP_RETRY_AFTER.pop(_sid, None)


async def _cloud_execute_task_tracked(client, task, engine_name=""):
    _tid = (task or {}).get("id", "") if isinstance(task, dict) else ""
    if _tid:
        _ACTIVE_TASK_IDS.add(_tid)
    try:
        return await _cloud_execute_task(client, task, engine_name)
    finally:
        if _tid:
            _ACTIVE_TASK_IDS.discard(_tid)


def _pcfg_for_ledger_row(provider_configs, rec):
    cfgs = list((provider_configs or {}).values())
    pid = str((rec or {}).get("provider_id") or "")
    if pid:
        for cfg in cfgs:
            if str(cfg.get("provider_id") or "") == pid:
                return cfg
    plat = (rec or {}).get("platform") or ""
    if plat:
        _hits = [cfg for cfg in cfgs if (cfg.get("platform") or "") == plat]
        if len(_hits) == 1:
            return _hits[0]
        if len(_hits) > 1:
            return None
    return cfgs[0] if len(cfgs) == 1 else None


def _platform_adapter_for(pcfg):
    from src.domains.runtime.agents.sandbox.backends import get_adapter
    try:
        return get_adapter((pcfg or {}).get("platform", ""))
    except Exception as _e:
        log.warning(f"sweep: adapter lookup failed: {_e}")
        return None


def _platform_kill(pcfg, sandbox_id: str) -> tuple:
    ad = _platform_adapter_for(pcfg)
    if ad is None:
        return False, "no adapter for platform"
    try:
        prov = ad.build_provider(audit=None, credential=None, seccomp=None,
                                 alert_engine=None, config=dict(pcfg))
        ok = bool(prov.kill_sandbox(sandbox_id))
        return ok, "" if ok else "platform kill returned failure"
    except Exception as e:
        return False, str(e)[:200]


async def _sweep_bind_creating_rows(lg, provider_configs, rows, owner: str) -> int:
    if not rows:
        return 0
    _md_by_sid: dict = {}
    for cfg in list((provider_configs or {}).values()):
        ad = _platform_adapter_for(cfg)
        if ad is None or not hasattr(ad, "list_sandboxes"):
            continue
        try:
            items = await asyncio.to_thread(ad.list_sandboxes, dict(cfg)) or []
        except Exception as _e:
            log.warning(f"sweep: platform list failed ({cfg.get('platform')}): {_e}")
            continue
        for it in items:
            _md = (it.get("metadata") or {})
            if (_md.get("grape_owner") or "") == owner:
                _md_by_sid[it.get("sandbox_id") or ""] = _md
    bound = 0
    for rec in rows:
        _row_id = rec.get("row") or ""
        for sid, md in _md_by_sid.items():
            if (md.get("grape_row") or "") == _row_id and sid:
                lg.bind(_row_id, sid)
                log.warning(f"sweep: recovered sandbox_id {sid} for creating row {_row_id[:8]} "
                            f"via platform metadata.grape_row")
                bound += 1
                break
    return bound


async def _sandbox_sweep_once(provider_configs, device: str = "") -> dict:
    from src.domains.runtime.agents.sandbox.ledger import (
        get_ledger, owner_tag, LEASE_GRACE, CREATING_TIMEOUT,
    )

    lg = get_ledger()
    if lg is None:
        return {"skipped": "no_instance_anchor"}
    owner = owner_tag()
    now = time.time()
    stats = {"candidates": 0, "killed": 0, "kill_failed": 0, "lost": 0,
             "skipped_active": 0, "skipped_backoff": 0}

    _orphans = [r for r in lg.open_rows(owner=owner) if not (r.get("sandbox_id") or "")]
    if _orphans:
        try:
            _bound = await _sweep_bind_creating_rows(lg, provider_configs, _orphans, owner)
            if _bound:
                stats["recovered"] = _bound
        except Exception as _be:
            log.warning(f"sweep: creating-row recovery failed: {_be}")

    for rec in lg.open_rows(owner=owner):
        sid = rec.get("sandbox_id") or ""
        if not sid:
            if now - float(rec.get("created_at") or now) > CREATING_TIMEOUT:
                lg.drop_row(rec.get("row") or "", "lost",
                            last_error="creating without sandbox_id (platform miss)")
                stats["lost"] += 1
            continue
        _retry_at = _SWEEP_RETRY_AFTER.get(sid)
        if _retry_at and _retry_at > now:
            stats["skipped_backoff"] += 1
            continue
        _tid = rec.get("task_id") or ""
        if _tid and _tid in _ACTIVE_TASK_IDS:
            stats["skipped_active"] += 1
            continue
        try:
            _lease = float(rec.get("lease_expires_at") or 0)
            _hard = float(rec.get("hard_deadline") or 0)
        except Exception as _e:
            log.debug(f"cloud_worker: lease/hard value unparseable (treat as alive): {_e}")
            continue
        if (_lease and now < _lease + LEASE_GRACE) and (not _hard or now <= _hard):
            continue
        stats["candidates"] += 1
        _pcfg = _pcfg_for_ledger_row(provider_configs, rec)
        if _pcfg is None:
            log.warning(f"sweep: no provider config for sandbox {sid} "
                        f"(provider_id={rec.get('provider_id')!r}) — reported only")
            continue
        _ok, _err = await asyncio.to_thread(_platform_kill, _pcfg, sid)
        if _ok:
            lg.set_state(sid, "killed")
            _SWEEP_RETRY_AFTER.pop(sid, None)
            stats["killed"] += 1
            log.info(f"sweep: reaped idle sandbox {sid} "
                     f"(task={_tid or '-'} purpose={rec.get('purpose') or 'task'})")
            continue
        if _PROBE_RESOURCE_BUSY_CODE in str(_err):
            _attempts = int(rec.get("kill_attempts") or 0) + 1
            _step = max(1, int(os.environ.get("CLOUD_WORKER_SWEEP_BACKOFF_STEP_S", "60")))
            _cap = max(_step, int(os.environ.get("CLOUD_WORKER_SWEEP_BACKOFF_CAP_S", "300")))
            _backoff = min(_cap, _step * max(1, _attempts))
            _put_sweep_backoff(sid, now + _backoff, now)
            log.warning(f"sweep: platform resource busy ({_PROBE_RESOURCE_BUSY_CODE}) killing {sid}, "
                        f"backoff {_backoff}s (attempt {_attempts})")
        lg.bump_kill_attempts(sid, f"sweep kill failed: {_err}")
        stats["kill_failed"] += 1
        log.warning(f"sweep: kill failed for {sid} (attempts now "
                    f"{int(rec.get('kill_attempts') or 0) + 1}); will retry next round: {_err}")
    if any(v for k, v in stats.items() if k in ("killed", "kill_failed", "lost", "recovered")):
        log.info(f"sweep round: {stats}")
    return stats


async def _periodic_observe_once(provider_configs, client, device: str = "") -> dict:
    from datetime import datetime, timezone
    from src.domains.runtime.agents.sandbox.ledger import get_ledger, owner_tag
    lg = get_ledger()
    if lg is None:
        return {"skipped": "no_ledger"}
    owner = owner_tag()
    stats = {"observed": 0, "lost": 0, "platform_errors": 0}
    for _pid_key, cfg in list((provider_configs or {}).items()):
        ad = _platform_adapter_for(cfg)
        if ad is None or not hasattr(ad, "list_sandboxes"):
            continue
        try:
            items = await asyncio.to_thread(ad.list_sandboxes, dict(cfg))
        except Exception as _e:
            stats["platform_errors"] += 1
            continue
        if items is None:
            continue
        _pid = str(cfg.get("provider_id") or _pid_key)
        _seen = set()
        _batch: list = []
        for it in items:
            _sid = str(it.get("sandbox_id") or "")
            if not _sid:
                continue
            _seen.add(_sid)
            _rec = lg.get(sandbox_id=_sid) or {}
            _md = it.get("metadata") or {}
            if not _rec and str(_md.get("grape_owner") or "") != owner:
                continue
            _state = str(it.get("state") or "running")
            _gen = int(_rec.get("generation") or 0)
            _task = str(_rec.get("task_id") or _md.get("grape_task_id") or _md.get("task_id") or "")
            _batch.append({
                "provider_id": _pid, "instance_id": str(_rec.get("row") or ""),
                "sandbox_id": _sid, "state": _state,
                "generation": _gen, "task_id": _task,
                "observed_at": datetime.now(timezone.utc).isoformat(),
            })
        if _batch:
            try:
                _res = await client.report_sandbox_observed_batch(_batch)
                stats["observed"] += int((_res or {}).get("accepted") or 0)
            except Exception as _e:
                log.debug(f"periodic observe batch report failed provider={_pid}: {_e}")
        for _rec in lg.open_rows(owner=owner):
            _sid = str(_rec.get("sandbox_id") or "")
            if not _sid or str(_rec.get("provider_id") or "") != _pid or _sid in _seen:
                continue
            try:
                await client.report_sandbox_observed(
                    provider_id=_pid, sandbox_id=_sid, state="lost",
                    generation=int(_rec.get("generation") or 0) + 1,
                    worker_id=owner, task_id=str(_rec.get("task_id") or ""),
                    observed_at=datetime.now(timezone.utc).isoformat())
                lg.set_state(_sid, "lost", last_error="platform has no such sandbox (periodic observe)")
                stats["lost"] += 1
            except Exception as _e:
                log.debug(f"periodic observe lost report failed {_sid}: {_e}")
    return stats


async def _periodic_observe_loop(provider_configs, client, device: str = ""):
    try:
        _interval = max(30, int(os.environ.get("CLOUD_WORKER_RECONCILE_INTERVAL", "300")))
    except Exception:
        _interval = 300
    while True:
        await asyncio.sleep(_interval)
        try:
            _stats = await _periodic_observe_once(provider_configs, client, device)
            if _stats.get("observed") or _stats.get("lost") or _stats.get("platform_errors"):
                log.info(f"periodic observe: {_stats}")
        except asyncio.CancelledError:
            raise
        except Exception as _e:
            log.warning(f"periodic observe round failed: {_e}")


async def _sandbox_sweep_loop(provider_configs, device: str = ""):
    try:
        _interval = max(10, int(os.environ.get("CLOUD_WORKER_SWEEP_INTERVAL", "60")))
    except Exception:
        _interval = 60
    while True:
        await asyncio.sleep(_interval)
        try:
            _cfgs = _provider_configs or provider_configs or {}
            await _sandbox_sweep_once(_cfgs, device)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning(f"sandbox sweep round failed: {e}")


async def _reconcile_sandboxes_on_startup(provider_configs, device: str = "") -> dict:
    from src.domains.runtime.agents.sandbox.ledger import get_ledger, owner_tag, TERMINAL_STATES

    lg = get_ledger()
    if lg is None:
        log.info("startup reconcile: skipped (no instance anchor — ledger disabled)")
        return {"skipped": "no_instance_anchor"}
    owner = owner_tag()
    _platform: dict = {}
    _plat_err: list = []
    _unsupported: list = []
    _listed_pids: set = set()
    for _pid_key, cfg in list((provider_configs or {}).items()):
        ad = _platform_adapter_for(cfg)
        if ad is None or not hasattr(ad, "list_sandboxes"):
            continue
        try:
            items = await asyncio.to_thread(ad.list_sandboxes, dict(cfg))
        except Exception as _e:
            _plat_err.append(str(_e)[:120])
            continue
        if items is None:
            _unsupported.append(str(cfg.get("provider_id") or _pid_key))
            continue
        _listed_pids.add(str(cfg.get("provider_id") or _pid_key))
        for it in items:
            _sid = it.get("sandbox_id") or ""
            if _sid:
                _platform[_sid] = it
    _rows = lg.rows()
    _ledger_ids = {r.get("sandbox_id") for r in _rows if r.get("sandbox_id")}
    _lost = 0
    for rec in _rows:
        _sid = rec.get("sandbox_id") or ""
        if not _sid or (rec.get("state") or "") in TERMINAL_STATES:
            continue
        _rec_pid = str(rec.get("provider_id") or "")
        if not _rec_pid or _rec_pid not in _listed_pids:
            continue
        if _sid not in _platform:
            lg.set_state(_sid, "lost", last_error="platform has no such sandbox (startup reconcile)")
            _lost += 1
    try:
        _cap = max(1, int(os.environ.get("CLOUD_WORKER_RECONCILE_MAX_METADATA", "200")))
    except Exception:
        _cap = 200
    _unknown = [sid for sid in _platform if sid not in _ledger_ids]
    _by_purpose: dict = {}
    _mine = 0
    try:
        _budget_s = max(0.0, float(os.environ.get(
            "CLOUD_WORKER_RECONCILE_BUDGET_S", "10")))
    except Exception:
        _budget_s = 10.0
    _meta_deadline = time.monotonic() + _budget_s
    _budget_hit = False
    for sid in _unknown[:_cap]:
        if time.monotonic() > _meta_deadline:
            _budget_hit = True
            log.warning(f"startup reconcile: metadata lookup budget {_budget_s:.0f}s "
                        f"exceeded, {len(_unknown) - _unknown.index(sid)} candidate(s) "
                        f"left unlabeled this round")
            break
        _md = _platform[sid].get("metadata") or {}
        if not _md:
            for cfg in list((provider_configs or {}).values()):
                ad = _platform_adapter_for(cfg)
                if ad is None or not hasattr(ad, "sandbox_metadata"):
                    continue
                try:
                    _md = await asyncio.to_thread(ad.sandbox_metadata, dict(cfg), sid) or {}
                    break
                except Exception:
                    _md = {}
        _who = (_md.get("grape_owner") or "unknown")
        if _who == "unknown":
            _by_purpose["unknown"] = _by_purpose.get("unknown", 0) + 1
            continue
        if _who == "server":
            _by_purpose["server"] = _by_purpose.get("server", 0) + 1
            continue
        if _who != owner:
            _by_purpose["other_owner"] = _by_purpose.get("other_owner", 0) + 1
            continue
        _mine += 1
        _pp = (_md.get("grape_purpose") or "unknown")
        _by_purpose[_pp] = _by_purpose.get(_pp, 0) + 1
    _report = {
        "ledger_rows": len(_rows),
        "platform_sandboxes": len(_platform),
        "ledger_only_lost": _lost,
        "platform_only_total": len(_unknown),
        "platform_only_by_purpose": _by_purpose,
        "platform_only_mine": _mine,
        "platform_errors": _plat_err,
        "platform_unsupported": _unsupported,
        "metadata_budget_exceeded": _budget_hit,
    }
    if _lost or _unknown:
        log.warning(f"startup reconcile (report-only, no auto-kill): {_report}")
        if _mine:
            log.warning(f"startup reconcile: {_mine} platform sandbox(es) carry "
                        f"grape_owner={owner} but are missing from the on-disk ledger "
                        f"(before={_by_purpose}) — reported only per D3")
    else:
        log.info(f"startup reconcile: clean ({_report})")
    return _report


def _retire_revoked_credential(reason: str) -> None:
    from src.domains.runtime.engine.worker_retire import retire_unit
    retire_unit(f"credential revoked ({reason})")


async def _cloud_run_loop(client, runtime_ids, config, engine_by_rid, installed, device_name):
    from src.domains.runtime.engine.agent import _run_loop as run_loop
    from src.domains.runtime.engine.agent import _note_credential_invalid
    from src.domains.runtime.engine.client import CredentialRevokedError

    _name_by_rid = {rid: (nm or "").split("-")[0] for rid, nm in (engine_by_rid or {}).items()}

    _whoami_401_streak = 0
    _whoami_tick = 0
    _probe_fail_count = 0
    _last_platform_tids: dict = {}

    def _retire_and_exit(message: str, note_reason: str, retire_reason: str) -> None:
        """401 收口：log → 落终态 → 退役 unit → 退出。

        whoami 与 refresh 两条入口共用：终态先落库，重启后由启动闸门零 HTTP 拦下；
        unit 退场（disable --now）挡住 systemd 的 Restart 与开机 wants 软链。
        """
        log.error(message)
        _note_credential_invalid(client, device_name, installed, reason=note_reason)
        _retire_revoked_credential(retire_reason)
        sys.exit(1)

    async def _template_refresh_loop():
        nonlocal _whoami_401_streak, _whoami_tick, _probe_fail_count
        _fail_streak = 0
        _base_interval = config.get("refresh_base_interval", 60)
        _fail_threshold = int(config.get("refresh_fail_threshold", 3))
        _max_interval = config.get("refresh_max_interval", 600)
        while True:
            try:
                _new_rid_by_name, _deleted, _all_runtimes = await _refresh_templates(client, config, runtime_ids)
                await _refresh_provider_configs(client)
                _fail_streak = 0
                _evt = config.get("probe_watch_trigger")
                if _evt is not None:
                    _seen: dict = {}
                    for _pc in list((_provider_configs or {}).values()):
                        _ep = (_pc.get("api_url") or _pc.get("endpoint") or "").strip()
                        _pk = (_pc.get("name") or _ep or "").strip()
                        if not _pk:
                            continue
                        _old_ids = _last_platform_tids.get(_pk)
                        if not _ep:
                            _seen[_pk] = _old_ids or set()
                            continue
                        try:
                            from src.domains.runtime.agents.sandbox.backends import get_adapter as _ga
                            _ad = _ga(_pc.get("platform", ""))
                            if not _ad or not hasattr(_ad, "list_templates"):
                                _seen[_pk] = _old_ids or set()
                                continue
                            _extra_cfg = _pc.get("extra_config") or {}
                            _scan = await asyncio.to_thread(_ad.list_templates, {
                                "api_url": _ep,
                                "api_key": _pc.get("api_key", ""),
                                **({"gateway_ip": _extra_cfg["gateway_ip"]}
                                   if _extra_cfg.get("gateway_ip") else {}),
                                **({"gateway_url": _extra_cfg["gateway_url"]}
                                   if _extra_cfg.get("gateway_url") else {}),
                            })
                            if _scan is None:
                                _seen[_pk] = _old_ids or set()
                                continue
                            _seen[_pk] = {(t.get("template_id") or "").strip()
                                          for t in (_scan or [])
                                          if (t.get("template_id") or "").strip()}
                        except Exception as _se:
                            _seen[_pk] = _old_ids or set()
                            log.debug(f"[engine-probe] watch scan failed for {_pk}: {_se}")
                    _new_tids = set()
                    for _pk, _ids in _seen.items():
                        if _pk in _last_platform_tids:
                            _new_tids |= (_ids - _last_platform_tids[_pk])
                    for _pk in list(_last_platform_tids.keys()):
                        if _pk not in _seen:
                            del _last_platform_tids[_pk]
                    _last_platform_tids.clear()
                    _last_platform_tids.update(_seen)
                    if _new_tids:
                        log.info(f"[engine-probe] watch: {len(_new_tids)} new platform "
                                 f"template id(s) detected, waking probe loop: "
                                 f"{sorted(t[:16] for t in _new_tids)}")
                        _evt.set()
                _whoami_tick += 1
                if _whoami_tick % 5 == 0:
                    from src.domains.runtime.engine.client import CredentialRevokedError as _CRE
                    try:
                        await _whoami_follow_and_guard(client)
                        _whoami_401_streak = 0
                    except RuntimeError:
                        raise
                    except _CRE as _we:
                        if getattr(_we, "revoked_deleted", False):
                            _retire_and_exit(
                                f"credential revoked-deleted (credential id="
                                f"{getattr(_we, 'credential_id', 0)}), retiring",
                                "revoked-deleted signal on whoami",
                                "whoami 401 revoked-deleted signal")
                        _whoami_401_streak += 1
                        log.warning(f"[whoami] auth failure streak={_whoami_401_streak}: {_we}")
                        if _whoami_401_streak >= 5:
                            _retire_and_exit("credential revoked (whoami 401/403 x5), retiring",
                                             "401/403 on whoami x5", "whoami 401/403 x5")
                    except Exception as _we:
                        log.warning(f"[whoami] follow failed: {_we}")
                from src.domains.runtime.engine.instances import instance_name as _insn
                if _all_runtimes is not None:
                    _installed_live[:] = _all_runtimes
                for _n, _rid in (_new_rid_by_name or {}).items():
                    if _rid and _rid not in runtime_ids:
                        runtime_ids.append(_rid)
                        engine_by_rid[_rid] = _insn(_n, device_name, 0)
                        _name_by_rid[_rid] = _n
                        log.info(f"runtime {_n} (rid={_rid}) added to heartbeat list")
                for _dn in (_deleted or set()):
                    for _rid in [r for r in runtime_ids if _name_by_rid.get(r) == _dn]:
                        runtime_ids.remove(_rid)
                        _installed_live[:] = [r for r in _installed_live if r.get("name") != _dn]
                        log.info(f"runtime {_dn} (rid={_rid}) removed from heartbeat list")
            except _CRE as _we_sig:
                if getattr(_we_sig, "revoked_deleted", False):
                    _retire_and_exit(
                        f"credential revoked-deleted (credential id="
                        f"{getattr(_we_sig, 'credential_id', 0)}), retiring",
                        "revoked-deleted signal on refresh",
                        "refresh 401 revoked-deleted signal")
                _whoami_401_streak += 1
                log.warning(f"[refresh] credential revoked streak={_whoami_401_streak}")
                if _whoami_401_streak >= 5:
                    _retire_and_exit("credential revoked (refresh 401 x5), retiring",
                                     "401 on template refresh x5", "refresh 401 x5")
            except Exception as e:
                _fail_streak += 1
                log.warning(f"template refresh failed (streak={_fail_streak}): {e}")
            _interval = _base_interval if _fail_streak < _fail_threshold else min(
                _base_interval * (2 ** (_fail_streak - _fail_threshold)), _max_interval)
            _gateway_due = getattr(client, "_credential_gateway_403_next_at", None)
            if _gateway_due is not None:
                _interval = max(_interval, float(_gateway_due) - time.monotonic())
            await asyncio.sleep(_interval)

    _installed_live = list(installed or [])
    _orig_installed = installed

    _refresh_task = asyncio.create_task(_template_refresh_loop())
    log.info(f"run_loop starting: runtime_ids={runtime_ids} poll={config['poll_interval']}s")
    try:
        await run_loop(
            client, runtime_ids,
            poll_interval=config["poll_interval"],
            heartbeat_interval=config["heartbeat_interval"],
            max_concurrent=config["max_concurrent"],
            engine_by_rid=engine_by_rid,
            installed=_installed_live,
            device_name=device_name,
            _execute_fn=_cloud_execute_task_tracked,
            claim_wait_seconds=config.get("claim_wait_seconds", 0.0),
        )
    except CredentialRevokedError as _revoked:
        _note_credential_invalid(client, device_name, _installed_live,
                                 reason=f"credential revoked in run loop ({_revoked})")
        _retire_revoked_credential(str(_revoked))
        raise
    finally:
        _refresh_task.cancel()
        try:
            await _refresh_task
        except asyncio.CancelledError:
            pass


def _startup_engine_by_rid(client, ids, runtimes, device_name):
    from src.domains.runtime.engine.agent import (
        _engine_by_rid_from_register, _register_partial_ids,
    )
    engine_by_rid = _engine_by_rid_from_register(client, ids, runtimes, device_name)
    partial_ids = _register_partial_ids(client)
    if partial_ids:
        log.warning(
            f"cloud_worker register reply carried invalid runtime id(s) {partial_ids}; "
            f"mapped rids to engines by name, missing engine(s) will be backfilled "
            f"by the periodic re-register")
    return engine_by_rid


_WORKER_JOB_CAPABILITIES = ("probe", "health", "scan", "observe", "cleanup",
                            "check_template", "kill_sandbox", "validate_cred")


def _worker_job_capabilities() -> list:
    return list(_WORKER_JOB_CAPABILITIES)


_SCAN_TEMPLATE_REPORT_LIMIT = 5000


_WORKER_JOB_HANDLER_DECLS: "tuple[tuple[str, str], ...]" = (
    ("health", "health"),
    ("scan", "scan"),
    ("observe", "observe"),
    ("cleanup", "cleanup"),
    ("check_template", "check_template"),
    ("kill_sandbox", "kill_sandbox"),
    ("validate_cred", "validate_cred"),
)


def _worker_job_adapter(pcfg: dict):
    from src.domains.runtime.agents.sandbox.backends import get_adapter
    adapter = get_adapter(str(pcfg.get("platform") or ""))
    if adapter is None:
        raise RuntimeError("adapter unavailable")
    return adapter


class _WorkerJobHandlers:

    def __init__(self, client, device: str):
        self.client = client
        self.device = str(device or "")

    async def health(self, pcfg: dict, template_ref: str = "",
                     payload: dict | None = None) -> dict:
        adapter = _worker_job_adapter(pcfg)
        healthy, reason = await asyncio.to_thread(adapter.health_check, pcfg)
        return {"healthy": bool(healthy), "reason": str(reason or "")[:500]}

    async def observe(self, pcfg: dict, template_ref: str = "",
                      payload: dict | None = None) -> dict:
        adapter = _worker_job_adapter(pcfg)
        if not hasattr(adapter, "list_sandboxes"):
            raise RuntimeError("list_sandboxes unsupported")
        items = await asyncio.to_thread(adapter.list_sandboxes, pcfg)
        if items is None:
            raise RuntimeError("list_sandboxes unsupported")
        from datetime import datetime, timezone
        _evs = []
        for it in (items or []):
            _sid = str(it.get("sandbox_id") or "")
            if not _sid:
                continue
            _md = dict(it.get("metadata") or {})
            _evs.append({
                "provider_id": str(pcfg.get("provider_id") or ""),
                "sandbox_id": _sid,
                "state": str(it.get("state") or "running"),
                "generation": 0,
                "observed_at": datetime.now(timezone.utc).isoformat(),
                "task_id": str(_md.get("grape_task_id") or ""),
                "template_id": str(it.get("template_id") or _md.get("grape_template_id") or ""),
                "template_name": str(it.get("template_name") or _md.get("grape_template_name") or ""),
                "engine_type": str(it.get("engine_type") or _md.get("grape_engine_type") or ""),
            })
        if _evs:
            await self.client.report_sandbox_observed_batch(_evs)
        return {"observed": len(_evs)}

    async def cleanup(self, pcfg: dict, template_ref: str = "",
                      payload: dict | None = None) -> dict:
        adapter = _worker_job_adapter(pcfg)
        _list_fn = getattr(adapter, "list_sandboxes", None)
        if not callable(_list_fn):
            return {"killed": [], "status": "unsupported",
                    "reason": "list_sandboxes not implemented by adapter"}
        items = await asyncio.to_thread(_list_fn, pcfg)
        if items is None:
            return {"killed": [], "status": "unsupported",
                    "reason": "list_sandboxes unsupported"}
        killed = []
        for it in (items or []):
            md = dict((it or {}).get("metadata") or {})
            if str(md.get("grape_purpose") or "").lower() != "probe":
                continue
            if str((it or {}).get("state") or "").lower() not in ("running", "creating", "pending"):
                continue
            sid = str((it or {}).get("sandbox_id") or "")
            if sid and await asyncio.to_thread(adapter.kill_sandbox, pcfg, sid):
                killed.append(sid)
        return {"killed": killed}

    async def validate_cred(self, pcfg: dict, template_ref: str = "",
                            payload: dict | None = None) -> dict:
        adapter = _worker_job_adapter(pcfg)
        try:
            _tpls = await asyncio.to_thread(adapter.list_templates, pcfg)
        except Exception as _ve:
            _vmsg = str(_ve)
            _vlow = _vmsg.lower()
            if ("401" in _vmsg or "403" in _vmsg or "unauthorized" in _vlow
                    or "forbidden" in _vlow or "invalid api key" in _vlow
                    or "authentication" in _vlow):
                return {"status": "invalid",
                        "error": ("platform rejected the credential: "
                                  + _vmsg[:400])}
            raise
        if _tpls is None:
            return {"status": "invalid",
                    "error": "list_templates unsupported by this adapter"}
        return {"status": "ok", "templates": len(_tpls or [])}

    async def check_template(self, pcfg: dict, template_ref: str = "",
                             payload: dict | None = None) -> dict:
        adapter = _worker_job_adapter(pcfg)
        tpls = await asyncio.to_thread(adapter.list_templates, pcfg)
        if tpls is None:
            raise RuntimeError("list_templates unsupported")
        _ref = str((payload or {}).get("template_id") or template_ref or "")
        _hit = next((t for t in (tpls or [])
                     if isinstance(t, dict)
                     and str(t.get("template_id") or "") == _ref), None)
        if _hit is None:
            return {"status": "not_found",
                    "error": f"template {_ref} not found on platform"}
        _st = str(_hit.get("status") or "").lower()
        if _st in ("ready", "ok"):
            return {"status": "ok", "error": ""}
        return {"status": "not_ready",
                "error": f"template {_ref} status={_st or 'unknown'}"}

    async def kill_sandbox(self, pcfg: dict, template_ref: str = "",
                           payload: dict | None = None) -> dict:
        adapter = _worker_job_adapter(pcfg)
        _sid = str((payload or {}).get("sandbox_id") or template_ref or "")
        if not _sid:
            raise RuntimeError("kill_sandbox requires sandbox id")
        _ok = await asyncio.to_thread(adapter.kill_sandbox, pcfg, _sid)
        return {"status": "killed" if _ok else "kill_failed",
                "sandbox_id": _sid}

    async def scan(self, pcfg: dict, template_ref: str = "",
                   payload: dict | None = None) -> dict:
        adapter = _worker_job_adapter(pcfg)
        scanned = await asyncio.to_thread(adapter.list_templates, pcfg)
        if scanned is None:
            raise RuntimeError("list_templates unsupported")
        _tpls = []
        for t in (scanned or []):
            if not isinstance(t, dict) or not t.get("template_id"):
                continue
            _tpls.append({"template_id": t.get("template_id", ""),
                          "alias": t.get("name", ""),
                          "status": str(t.get("status") or ""),
                          "description": t.get("description", "")})
        _rep = {}
        if _tpls:
            _rep = await self.client.sandbox_provider_report(
                platform=str(pcfg.get("platform") or ""),
                device_name=self.device, templates=_tpls, template_engines=[]) or {}
        _truncated = len(_tpls) > _SCAN_TEMPLATE_REPORT_LIMIT
        return {"scanned": len(_tpls),
                "valid": len([t for t in _tpls
                              if t.get("status", "").lower() in ("ready", "ok")]),
                "added": int((_rep or {}).get("added") or 0),
                "updated": int((_rep or {}).get("updated") or 0),
                "disabled": int((_rep or {}).get("disabled") or 0),
                "templates": _tpls[:_SCAN_TEMPLATE_REPORT_LIMIT],
                "templates_total": len(_tpls),
                "templates_truncated": _truncated}

def _build_worker_job_registry(handlers: "_WorkerJobHandlers") -> dict:
    registry: dict = {}
    for job_type, handler_name in _WORKER_JOB_HANDLER_DECLS:
        if job_type in registry:
            raise RuntimeError(f"duplicate worker job handler: {job_type}")
        handler = getattr(handlers, handler_name, None)
        if handler is None or not callable(handler):
            raise RuntimeError(f"worker job handler missing: {handler_name}")
        registry[job_type] = handler
    return registry


async def _dispatch_worker_job(registry: dict, pcfg: dict, job_type: str,
                               template_ref: str = "",
                               payload: dict | None = None) -> dict:
    handler = registry.get(str(job_type or "").lower())
    if handler is None:
        raise RuntimeError(f"unsupported job_type {job_type}")
    return await handler(pcfg, template_ref, payload)


def _probe_executor_enabled() -> bool:
    return True


def _init_sandbox_components_or_raise():
    try:
        from src.domains.runtime.agents.sandbox.bootstrap import init_sandbox_components
        init_sandbox_components()
    except Exception as e:
        log.error("sandbox/policy init failed (fail-closed): %s", type(e).__name__)
        raise


def main():
    os.environ.setdefault("GRAPE_RUNTIME_MODE", "cloud_worker")

    config = _load_config()

    if not config.get("enabled", True):
        print("cloud_worker is disabled (enabled=false in config or CLOUD_WORKER_ENABLED env), exiting", file=sys.stderr)
        sys.exit(0)

    if _auto_template_probe_enabled():
        log.warning("[engine-probe] auto probe ENABLED by CLOUD_WORKER_AUTO_TEMPLATE_PROBE; "
                    "worker startup may create temporary probe sandboxes")
    else:
        log.info("[engine-probe] auto probe disabled (CLOUD_WORKER_AUTO_TEMPLATE_PROBE unset/0); "
                 "templates reported without engines, manual Admin Probe only")
    os.environ.setdefault("GRAPE_WORKER_PROVIDER", config.get("provider", "devbox"))
    os.environ.setdefault("RUNTIME_SERVER_URL", config["server_url"])
    worker_key = os.environ.get("CLOUD_WORKER_TOKEN", "").strip()
    if not worker_key:
        print("CLOUD_WORKER_TOKEN not set — generate a sandbox credential on the grape WebUI, "
              "then use install-worker.sh --token <rta_...> --server <url> to install.", file=sys.stderr)
        sys.exit(1)
    os.environ.setdefault("RUNTIME_TOKEN", worker_key)

    from src.domains.runtime.engine.agent import _startup_credential_guard
    _cloud_credential_marker = _startup_credential_guard(worker_key)

    _init_sandbox_components_or_raise()

    from src.domains.runtime.engine.isolated_pidns import run_startup_gate
    run_startup_gate(log)

    async def _probe_templates_engines(adapter, pcfg, tpl_list, device) -> tuple[list, int]:
        import asyncio as _aio
        import time as _time_mod
        import datetime as _datetime
        _max = int(os.environ.get("PROBE_TEMPLATES_MAX", "8"))
        _cur_ver = _current_worker_version()
        _neg_cache, _cache_invalid_reason, _cache_pruned = _load_probe_cache(_cur_ver)
        if _cache_invalid_reason:
            log.info(f"[engine-probe] probe-cache invalidated: reason={_cache_invalid_reason}")
        _tid_list = [t for t in (tpl_list or []) if (t.get("template_id") or "").strip()]
        _cached_hits = [t for t in _tid_list
                        if _probe_cache_entry_hit(
                            _neg_cache.get((t.get("template_id") or "").strip(), {}))]
        if _cached_hits:
            log.info(f"[engine-probe] negative cache hit: {len(_cached_hits)}/{len(_tid_list)} "
                     f"templates already probed OK, skipping them")
        _tid_list = [t for t in _tid_list
                     if not _probe_cache_entry_hit(
                         _neg_cache.get((t.get("template_id") or "").strip(), {}))]
        _pre_cap = len(_tid_list)
        if _pre_cap > _max:
            log.warning(f"[engine-probe] template count {_pre_cap} > cap {_max} "
                         f"(PROBE_TEMPLATES_MAX) — probing first {_max} this round, rest "
                         f"deferred to the retry loop")
            _tid_list = _tid_list[:_max]
        _deferred = _pre_cap - len(_tid_list)
        tpl_list = _tid_list
        out = []
        _probe_failed = 0
        _leak_watch: set = set()


        _total = len([t for t in (tpl_list or []) if (t.get("template_id") or "").strip()])
        log.info(f"[engine-probe] start: {_total} templates, ~20-40s each (creates a "
                 f"temporary sandbox per template, kills it right after)")
        _done = 0
        _transient_max_attempts = _auto_probe_max_attempts()
        _transient_backoffs = _probe_transient_backoffs(_transient_max_attempts)
        for t in (tpl_list or []):
            _tid = (t.get("template_id") or "").strip()
            if not _tid:
                continue
            _done += 1
            _t0 = _time_mod.monotonic()
            log.info(f"[engine-probe] [{_done}/{_total}] creating sandbox for template "
                     f"{_tid[:24]} ...")


            _engines = None
            try:
                _engines = await _aio.to_thread(
                    run_probe_template, adapter, pcfg, _tid,
                    device=device,
                    label=f"[{_done}/{_total}] template {_tid[:24]}",
                    max_attempts=_transient_max_attempts,
                    backoffs=_transient_backoffs,
                    leak_watch=_leak_watch,
                    sleep_fn=_time_mod.sleep)
            except Exception as _pe:
                _dt = _time_mod.monotonic() - _t0
                log.warning(f"[engine-probe] [{_done}/{_total}] template {_tid[:24]} probe "
                            f"failed ({_dt:.0f}s): {_pe}")
                _engines = None
                _probe_failed += 1
            if _engines is not None:
                _dt = _time_mod.monotonic() - _t0
                if _engines:
                    out.append({"template_id": _tid, "engines": _engines})
                    log.info(f"[engine-probe] [{_done}/{_total}] {pcfg.get('name', '?')} template "
                             f"{_tid[:24]}: {[e['engine'] for e in _engines]} ({_dt:.0f}s)")
                else:
                    out.append({"template_id": _tid, "engines": []})
                    log.info(f"[engine-probe] [{_done}/{_total}] {pcfg.get('name', '?')} template "
                             f"{_tid[:24]}: no engines ({_dt:.0f}s)")
        if _leak_watch:
            try:
                from cubesandbox.sandbox import Sandbox as _Sb, Config as _Cfg
                _cfg = _Cfg(api_url=(pcfg.get("api_url") or pcfg.get("endpoint") or ""),
                            api_key=pcfg.get("api_key", ""))
                for _round in range(3):
                    _alive = []
                    _items = _Sb.list(_cfg)
                    _items = _items if isinstance(_items, list) else _items.get("sandboxes") or []
                    _sid_state = {}
                    for _d in _items:
                        _sid_state[_d.get("sandboxID") or _d.get("sandbox_id") or ""] = _d
                    for _sid in _leak_watch:
                        if _sid and _sid in _sid_state:
                            try:
                                _Sb.connect(_sid, config=_cfg).kill()
                                _alive.append(_sid)
                            except Exception as _sk_e:
                                log.debug(f"[engine-probe] sweep kill {_sid} failed: {_sk_e}")
                    if not _alive:
                        break
                    _leak_watch = set(_alive)
                    _time_mod.sleep(2)
                if _alive:
                    log.error(f"[engine-probe] batch sweep: {len(_alive)} "
                              f"probe sandbox(s) still alive after 3 sweep rounds: {sorted(_alive)}")
                else:
                    log.info("[engine-probe] batch sweep: all probe sandboxes terminated")
            except Exception as _se:
                log.warning(f"[engine-probe] batch sweep failed: {_se}")

        try:
            os.makedirs(_cred_state_dir(), exist_ok=True)
            _new = dict(_neg_cache)
            _probed_at = _datetime.datetime.now(_datetime.timezone.utc).isoformat()
            for entry in out:
                if any(e.get("source") == "cache" for e in entry.get("engines", []) or []):
                    continue
                if _engines_are_partial(entry.get("engines") or []):
                    log.warning(f"[engine-probe] partial probe result for template "
                                f"{entry.get('template_id')} not cached")
                    continue
                _new[entry["template_id"]] = _probe_cache_entry(
                    entry.get("engines") or [], _probed_at)
            with open(_probe_state_json_path(), "w", encoding="utf-8") as f:
                _write_ver = _probe_cache_write_version(_cur_ver)
                json.dump({"worker_version": _write_ver, "templates": _new}, f,
                          ensure_ascii=False, indent=1)
            log.info(f"[engine-probe] probe-cache written: version={_write_ver or '(empty)'} "
                     f"entries={len(_new)} ttl={_probe_cache_ttl()}s")
        except Exception as _ce:
            log.warning(f"[engine-probe] negative cache write failed: {_ce}")
        for t in _cached_hits:
            _tid = (t.get("template_id") or "").strip()
            _hit = _neg_cache.get(_tid, {})
            out.append({"template_id": _tid,
                        "engines": [{"engine": e, "version": "", "source": "cache"}
                                    for e in (_hit.get("engines") or [])]})
        log.info(f"[engine-probe] done: {len(out)}/{_total} templates probed OK this round, "
                 f"{_probe_failed + _deferred} pending (failed/deferred)")
        return out, _probe_failed + _deferred

    from src.domains.runtime.engine.agent import (
        _clear_credential_terminal, _note_credential_invalid,
        _register_http_status, _register_with_credential_retry,
        _wait_for_credential_reset,
    )
    from src.domains.runtime.engine.client import (
        CredentialRevokedError, RuntimeClient,
    )

    async def _amain() -> int:
        client = RuntimeClient(config["server_url"], worker_key)
        if _cloud_credential_marker:
            try:
                await _wait_for_credential_reset(client, _cloud_credential_marker)
            except CredentialRevokedError as _revoked:
                log.error("credential revoked while waiting for reset: "
                          f"{_revoked}")
                _retire_revoked_credential(str(_revoked))
                return 1
            _clear_credential_terminal()
        from src.domains.runtime.engine import os_adapter as _os_adapter
        device = config["device_name"] or _os_adapter.hostname()
        _job_registry = _build_worker_job_registry(_WorkerJobHandlers(client, device))

        try:
            templates = await client.get_templates()
        except CredentialRevokedError as _revoked:
            log.error(f"credential revoked while fetching sandbox-templates: {_revoked}")
            _note_credential_invalid(client, device, [],
                                     reason=f"401 on startup templates ({_revoked})")
            _retire_revoked_credential(str(_revoked))
            return 1
        except Exception as e:
            log.error(f"Failed to fetch sandbox-templates on startup: {e}")
            return 4

        runtimes = _expand_templates(templates or [])
        if not runtimes:
            log.info("No engines yet (no templates / no engine bindings) — started with empty engine list. "
                     "Bind engines on the grape WebUI (platform detail page); they will register within ~60s "
                     "via the template refresh loop.")

        try:
            ids, probe_url = await _register_with_credential_retry(
                client, runtimes, device_name=device,
                cli_version="cloud-worker-1.0",
                reregister_interval=float(config.get("refresh_base_interval", 60) or 60))
        except CredentialRevokedError as _revoked:
            _status, _ = _register_http_status(client)
            _reason = (f"{_status} credential rejected (startup register)"
                       if _status in (401, 403)
                       else f"401 on startup register ({_revoked})")
            _note_credential_invalid(client, device, runtimes, reason=_reason)
            log.error(f"register rejected with a revoked credential: {_revoked}")
            _retire_revoked_credential(str(_revoked))
            return 1
        _startup_status, _ = _register_http_status(client)
        _startup_gateway_blocked = (not ids) and _startup_status == 403
        if not ids:
            if not runtimes and not _startup_gateway_blocked:
                log.info("Registered with empty engine list (no engines bound yet)")
                ids = []
            else:
                log.error("Register failed (check key file / server URL) (exit_code=4)")
                return 4

        _clear_credential_terminal()


        _refresh_templates._last_runtimes = runtimes
        _refresh_templates._last_hash = hashlib.md5(
            json.dumps(sorted(runtimes, key=lambda r: r.get("name", "")), sort_keys=True).encode()
        ).hexdigest()

        engine_by_rid = _startup_engine_by_rid(client, ids, runtimes, device)
        log.info(f"cloud_worker registered: {ids} -> {config['server_url']}, "
                 f"engines={list(engine_by_rid.values())}, "
                 f"provider={config['provider']}, "
                 f"poll={config['poll_interval']}s heartbeat={config['heartbeat_interval']}s")

        for rid in ids:
            await client.recover_orphans(rid)
        _probe_once_lock = asyncio.Lock()

        _evidence_anchor = {"ts": time.monotonic()}

        async def _report_providers_once() -> int:
            async with _probe_once_lock:
                return await _report_providers_once_locked()

        async def _report_providers_once_locked() -> int:
            _failed = 0
            _prov_cfgs = {}
            try:
                _prov_cfgs = await client.get_provider_configs()
            except Exception as _pe:
                log.warning(f"provider configs fetch for report failed: {_pe}")
                return 1
            for _pcfg in (_prov_cfgs or {}).values():
                _p_endpoint = (_pcfg.get("api_url") or _pcfg.get("endpoint") or "").strip()
                if not _p_endpoint:
                    _failed += 1
                    continue
                _tpl_list = []
                _adapter = None
                try:
                    from src.domains.runtime.agents.sandbox.backends import get_adapter
                    _adapter = get_adapter(_pcfg.get("platform", ""))
                    if _adapter and hasattr(_adapter, "list_templates"):
                        _tpl_scan = _adapter.list_templates({
                            "api_url": _p_endpoint,
                            "api_key": _pcfg.get("api_key", ""),
                            **({"gateway_ip": (_pcfg.get("extra_config") or {}).get("gateway_ip")} if (_pcfg.get("extra_config") or {}).get("gateway_ip") else {}),
                            **({"gateway_url": (_pcfg.get("extra_config") or {}).get("gateway_url")} if (_pcfg.get("extra_config") or {}).get("gateway_url") else {}),
                        })
                        if _tpl_scan is None:
                            log.info(f"platform '{_pcfg.get('platform')}' SDK not installed, skip template scan")
                            continue
                        _tpl_list = _tpl_scan
                except Exception as _te:
                    log.warning(f"platform template scan for report failed: {_te}")
                    _failed += 1
                _tpl_engines: list = []
                _auto_probe = _auto_template_probe_enabled()
                if _auto_probe and _adapter and "probe_engines" in getattr(_adapter, "MANIFEST", {}).get("capabilities", []):
                    _tpl_engines, _probe_failed_cnt = await _probe_templates_engines(
                        _adapter, _pcfg, _tpl_list, device)
                    _failed += _probe_failed_cnt
                elif not _auto_probe and _tpl_list:
                    log.info("[engine-probe] auto probe disabled; templates reported without engines")
                try:
                    _rep = await client.sandbox_provider_report(
                        platform=_pcfg.get("platform", ""),
                        device_name=device,
                        templates=[{"template_id": t.get("template_id", ""),
                                    "alias": t.get("name", ""),
                                    "status": str(t.get("status") or "ready"),
                                    "description": t.get("description", "")}
                                   for t in _tpl_list
                                   if t.get("template_id")],
                        template_engines=_tpl_engines,
                    )
                    if _rep and _rep.get("status", "ok") == "ok":
                        log.info(f"sandbox provider reported: provider_id={_rep.get('provider_id', '')} "
                                 f"templates={_rep.get('templates_upserted', 0)} "
                                 f"engines_detected={_rep.get('engines_detected', 0)}")
                        if any(_te.get("engines") for _te in (_tpl_engines or [])
                               if isinstance(_te, dict)):
                            _evidence_anchor["ts"] = time.monotonic()
                    else:
                        log.warning("sandbox provider report did not succeed (empty or "
                                    "non-ok response), counted as pending: "
                                    f"templates={len(_tpl_list)} engines={len(_tpl_engines)}")
                        _failed += 1
                except Exception as _re:
                    log.warning(f"sandbox provider report failed: {_re}")
                    _failed += 1
            return _failed

        _probe_fail_count = 0



        from src.domains.runtime.engine.sandbox_resource import (
            PROBE_EVIDENCE_TTL_SECONDS as _probe_evidence_ttl,
            probe_evidence_refresh_seconds as _probe_refresh_seconds,
        )
        _probe_max_backoff = int(os.environ.get("PROBE_RETRY_MAX_BACKOFF", "1800"))
        _probe_evidence_refresh = _probe_refresh_seconds()
        _probe_watch_interval = min(
            int(os.environ.get("PROBE_WATCH_INTERVAL", "600")), _probe_evidence_refresh)
        _watch_evt: asyncio.Event = config.setdefault("probe_watch_trigger", asyncio.Event())
        async def _probe_retry_loop():
            try:
                _backoff = max(1, int(os.environ.get("PROBE_RETRY_BASE_BACKOFF_S", "120")))
            except Exception:
                _backoff = 120
            _pending = _probe_fail_count
            _last_pending = None
            _stall_rounds = 0
            _first_round = True
            while True:
                if not _first_round:
                    if _pending:
                        await asyncio.sleep(_backoff)
                    else:
                        try:
                            await asyncio.wait_for(_watch_evt.wait(),
                                                   timeout=_probe_watch_interval)
                        except asyncio.TimeoutError as _to_e:
                            log.debug(f"[engine-probe] watch wait timed out: {_to_e}")
                        _watch_evt.clear()
                _first_round = False
                _pending = await _report_providers_once()
                if _pending:
                    if _last_pending is not None and _pending >= _last_pending:
                        _stall_rounds += 1
                    else:
                        _stall_rounds = 0
                    _last_pending = _pending
                    if _stall_rounds >= 3:
                        _backoff = _probe_max_backoff
                    else:
                        _backoff = min(_backoff * 2, _probe_max_backoff)
                    _evidence_age = time.monotonic() - _evidence_anchor["ts"]
                    _capped = probe_retry_wait(
                        pending=_pending, backoff=_backoff,
                        evidence_age=_evidence_age,
                        evidence_ttl=_probe_evidence_ttl,
                        evidence_refresh=_probe_evidence_refresh)
                    if _capped < _backoff:
                        log.info(f"[engine-probe] probe evidence expired "
                                 f"({_evidence_age:.0f}s > {_probe_evidence_ttl}s): "
                                 f"accelerating retry {_backoff}s -> {_capped}s "
                                 f"(recovery SLA)")
                        _backoff = _capped
                    log.info(f"[engine-probe] retry scheduled: {_pending} pending item(s) "
                             f"(unprobed templates or failed reports), next retry in {_backoff}s"
                             + (f" (stalled {_stall_rounds} rounds, max backoff)" if _stall_rounds >= 3 else ""))
                else:
                    _backoff = 120
                    _stall_rounds = 0
                    _last_pending = None
                    log.info(f"[engine-probe] all pending cleared; watching for new "
                             f"templates via refresh-loop scan (event-triggered, "
                             f"{_probe_watch_interval}s timeout fallback)")

        asyncio.create_task(_probe_retry_loop())

        provider_configs = await _fetch_provider_configs(client)
        try:
            from src.domains.runtime.agents.sandbox import sandbox_manager as _sm
            _sm.set_provider_configs(provider_configs)
        except Exception as e:
            log.warning(f"Failed to inject provider configs to sandbox_manager: {e}")

        try:
            await _whoami_follow_and_guard(client)
        except RuntimeError as _ge:
            log.error(f"startup guard failed: {_ge}")
            sys.exit(1)
        except Exception as _we:
            log.warning(f"startup whoami follow failed: {_we}")

        try:
            await _reconcile_sandboxes_on_startup(provider_configs, device)
        except Exception as _rce:
            log.warning(f"startup reconcile failed (non-fatal): {_rce}")

        asyncio.create_task(_sandbox_sweep_loop(provider_configs, device))
        asyncio.create_task(_periodic_observe_loop(provider_configs, client, device))

        _PROBE_STATE_REPORT_TIMEOUT = 15.0

        def _run_one_probe_job(adapter, pcfg, template_ref: str, job_id: str, _loop=None) -> list:
            _state_report = {"ok": False, "sandbox_id": "", "error": ""}

            def _probe_reporter(*, state, sandbox_id="", provider="", provider_id=0, **_kw):
                try:
                    from src.domains.runtime.agents.sandbox.backends.api import coerce_provider_id
                    _sid = str(sandbox_id or "")
                    if not _sid:
                        raise RuntimeError("state report carries no provider sandbox id")
                    if _loop is None or _loop.is_closed():
                        raise RuntimeError("worker event loop unavailable for state report")
                    try:
                        if asyncio.get_running_loop() is _loop:
                            raise RuntimeError("state reporter must run off the worker loop")
                    except RuntimeError as _rle:
                        if "off the worker loop" in str(_rle):
                            raise
                    _fut = asyncio.run_coroutine_threadsafe(
                        client.report_probe_sandbox_status(
                            job_id, issue_id="", repo_key="",
                            sandbox_id=_sid, state=state,
                            provider=provider, provider_id=coerce_provider_id(provider_id),
                            template_id=str(template_ref or ""),
                            desired_state=state),
                        _loop)
                    try:
                        _res = _fut.result(timeout=_PROBE_STATE_REPORT_TIMEOUT)
                    except Exception:
                        _fut.cancel()
                        raise
                    if _res is None:
                        raise RuntimeError("sandbox-status rejected by control plane")
                    _state_report["ok"] = True
                    _state_report["sandbox_id"] = _sid
                    return _res
                except Exception as _re:
                    _state_report["error"] = str(_re)
                    log.warning(f"[probe-job] {job_id} state report failed "
                                f"(state={state} sandbox={sandbox_id or '-'}): {_re}")
                    return None

            def _require_ledger_evidence() -> None:
                if _state_report["ok"] and _state_report["sandbox_id"]:
                    return
                raise RuntimeError(
                    "probe ledger missing: sandbox-status for probe job "
                    f"{job_id} was not accepted"
                    + (f" ({_state_report['error']})" if _state_report["error"] else ""))
            from src.domains.runtime.agents.sandbox.alert import AlertEngine
            prov = adapter.build_provider(
                audit=None, credential=None, seccomp=None,
                alert_engine=AlertEngine(),
                config=dict(pcfg, template_id=template_ref))
            inst = None
            _engines: list = []
            _entered = False
            try:
                inst = prov.create_sandbox(
                    task_id="",
                    template_id=template_ref, purpose="probe",
                    state_reporter=_probe_reporter)
                if hasattr(inst, "__enter__"):
                    with inst:
                        _entered = True
                        _require_ledger_evidence()
                        _engines = _probe_engines_accept_partial(
                            adapter, inst, f"probe job {job_id}")
                else:
                    _entered = True
                    _require_ledger_evidence()
                    _engines = _probe_engines_accept_partial(
                        adapter, inst, f"probe job {job_id}")
            except Exception as _exc:
                if not _entered and not _probe_instance_has_sandbox(inst):
                    _raise_probe_creation_exception(_exc)
                raise
            finally:
                if _entered or _probe_instance_has_sandbox(inst):
                    _sid, _sid_error = _read_probe_sandbox_id(inst, f"probe job {job_id}")

                    def _fallback_kill():
                        if not _sid:
                            return False
                        _killed = bool(adapter.kill_sandbox(pcfg, _sid))
                        if _killed:
                            _probe_reporter(
                                state="killed", sandbox_id=_sid,
                                provider=str(pcfg.get("platform") or ""),
                                provider_id=pcfg.get("provider_id") or 0)
                        return _killed

                    if not wait_probe_cleanup(
                            inst, label=f"probe job {job_id}",
                            fallback_kill=_fallback_kill if _sid else None):
                        raise ProbeCleanupFailed(
                            f"probe cleanup failed for job {job_id}; sandbox={_sid or '-'}"
                            + (f"; sandbox_id read failed: {_sid_error}" if _sid_error else ""))
            return _engines

        async def _probe_heartbeat(job_id: str, worker_name: str, trace_id: str = ""):
            while True:
                await asyncio.sleep(60)
                try:
                    await client.heartbeat_probe_job(job_id, worker_name=worker_name)
                except Exception as _he:
                    log.warning(f"[probe-job] {job_id} heartbeat failed "
                                f"trace_id={trace_id or '-'}: {_he}")

        async def _report_outbox_entry(rec: dict) -> bool:
            try:
                res = await client.report_probe_job(
                    str(rec.get("job_id") or ""),
                    provider_id=str(rec.get("provider_id") or ""),
                    status=str(rec.get("status") or "failed"),
                    engines=rec.get("engines") or [],
                    error=str(rec.get("error") or "")[:500],
                    worker_name=str(rec.get("worker_name") or ""),
                    result=rec.get("result") or {})
                if res and res.get("job_id"):
                    _probe_outbox_ack(str(rec.get("job_id") or ""))
                    return True
            except Exception as e:
                log.warning(f"[probe-job] outbox report failed "
                            f"trace_id={rec.get('trace_id') or '-'}: {e}")
            rec["attempts"] = int(rec.get("attempts") or 0) + 1
            if rec["attempts"] >= _PROBE_OUTBOX_MAX_ATTEMPTS:
                log.error(f"[probe-job] outbox drop after {rec['attempts']} attempts: "
                          f"job={rec.get('job_id')} trace_id={rec.get('trace_id') or '-'} "
                          f"error={rec.get('error')}")
                _probe_outbox_ack(str(rec.get("job_id") or ""))
            else:
                _probe_outbox_put(rec)
            return False

        async def _drain_probe_outbox() -> None:
            for rec in _probe_outbox_read():
                await _report_outbox_entry(rec)

        async def _report_probe_result(job_id: str, provider_id: str, status: str,
                                       engines: list, error: str, worker_name: str,
                                       result: dict | None = None,
                                       trace_id: str = "",
                                       traceparent: str = "") -> None:
            _result = dict(result or {})
            if traceparent:
                _result["_traceparent"] = str(traceparent)
            rec = {"job_id": job_id, "provider_id": provider_id, "status": status,
                   "engines": engines or [], "error": (error or "")[:500],
                   "result": _result, "worker_name": worker_name, "attempts": 0,
                   "trace_id": trace_id,
                   "created_at": __import__("datetime").datetime.now(
                       __import__("datetime").timezone.utc).isoformat()}
            _probe_outbox_put(rec)
            await _report_outbox_entry(rec)

        async def _run_worker_maintenance(pcfg: dict, job_type: str,
                                          template_ref: str = "",
                                          payload: dict | None = None) -> dict:
            return await _dispatch_worker_job(
                _job_registry, pcfg, job_type, template_ref, payload)

        async def _probe_job_loop():
            from src.domains.runtime.agents.sandbox.backends import get_adapter
            while True:
                try:
                    await _drain_probe_outbox()
                    _platforms = []
                    for _pc in list((_provider_configs or {}).values()):
                        _pf = str((_pc or {}).get("platform") or "")
                        if _pf and _pf not in _platforms and get_adapter(_pf) is not None:
                            _platforms.append(_pf)
                    _worker_name = f"worker:{device}"[:191]
                    job = await client.claim_probe_job(
                        platforms=_platforms,
                        worker_version=_current_worker_version(),
                        worker_name=_worker_name,
                        capabilities={"job_types": list(_WORKER_JOB_CAPABILITIES)},
                        limit=1)
                    if not job:
                        await asyncio.sleep(5)
                        continue
                    job_id = str(job.get("job_id") or "")
                    provider_id = str(job.get("provider_id") or "")
                    template_ref = str(job.get("template_ref") or "")
                    _job_payload = job.get("payload")
                    _trace_id = (str((_job_payload or {}).get("_trace_id") or "")
                                 if isinstance(_job_payload, dict) else "")
                    log.info(f"[probe-job] {job_id} claimed type={job.get('job_type') or 'probe'} "
                             f"provider={provider_id} trace_id={_trace_id or '-'}")
                    pcfg = (_provider_configs.get(provider_id)
                            or _provider_configs.get(int(provider_id) if provider_id.isdigit() else 0)
                            or {})
                    _job_type = str(job.get("job_type") or "probe").lower()
                    adapter = get_adapter(str(pcfg.get("platform") or ""))
                    if (not pcfg or adapter is None
                            or not hasattr(adapter, "build_provider")):
                        await _report_probe_result(
                            job_id, provider_id, "failed", [],
                            "provider config/adapter unavailable on worker", _worker_name,
                            trace_id=_trace_id)
                        continue
                    from src.kernel.otel import current_trace_id, feature_span, traceparent_header
                    from src.kernel.profiling import worker_job_profile
                    _payload_tp = (str((_job_payload or {}).get("_traceparent") or "")
                                   if isinstance(_job_payload, dict) else "")
                    _job_span = feature_span("worker_job.execute", {
                        "feature": "worker_job", "operation": "execute",
                        "provider_id": provider_id, "job_type": _job_type,
                        "job_id": job_id, "trace_id": _trace_id},
                        traceparent=_payload_tp)
                    with _job_span as _span, worker_job_profile(provider_id, _job_type):
                        _hb = asyncio.create_task(
                            _probe_heartbeat(job_id, _worker_name, _trace_id))
                        _span_tid = current_trace_id(_span)
                        if _span_tid:
                            _trace_id = _span_tid
                        try:
                            if _span is not None and _span.is_recording():
                                _span.set_attribute("trace_id", _trace_id)
                        except Exception as _span_err:
                            log.warning(f"trace_id span attribute failed: {_span_err}")
                        _job_tp = traceparent_header(_span)
                        try:
                            if _job_type in _job_registry:
                                _res = await _run_worker_maintenance(
                                    pcfg, _job_type, template_ref,
                                    job.get("payload") or {})
                                await _report_probe_result(
                                    job_id, provider_id, "succeeded", [], "",
                                    _worker_name, _res, trace_id=_trace_id,
                                    traceparent=_job_tp)
                                log.info(f"[probe-job] {job_id} {_job_type} succeeded "
                                         f"provider={provider_id} trace_id={_trace_id or '-'}")
                                continue
                            if _job_type != "probe":
                                raise RuntimeError(f"unsupported job_type {_job_type}")
                            engines = await asyncio.to_thread(
                                _run_one_probe_job, adapter, pcfg, template_ref, job_id,
                                asyncio.get_running_loop())
                            await _report_probe_result(
                                job_id, provider_id, "succeeded", engines, "", _worker_name,
                                trace_id=_trace_id, traceparent=_job_tp)
                            log.info(f"[probe-job] {job_id} succeeded engines={len(engines)} "
                                     f"provider={provider_id} template={template_ref} "
                                     f"trace_id={_trace_id or '-'} "
                                     f"worker_version={_current_worker_version()}")
                        except Exception as _pe:
                            _perr = str(_pe)
                            _pe_result = _probe_job_failure_result(_pe, _perr)
                            log.warning(f"[probe-job] {job_id} failed "
                                        f"trace_id={_trace_id or '-'}: {_perr}")
                            await _report_probe_result(
                                job_id, provider_id, "failed", [], _perr[:500], _worker_name,
                                _pe_result, trace_id=_trace_id, traceparent=_job_tp)
                        finally:
                            _hb.cancel()
                            try:
                                await _hb
                            except (asyncio.CancelledError, Exception) as _hbe:
                                log.debug(f"[probe-job] heartbeat drain on cancel: {type(_hbe).__name__}")
                except Exception as _le:
                    log.warning(f"[probe-job] claim loop error: {_le}")
                    await asyncio.sleep(5)

        if _probe_executor_enabled():
            asyncio.create_task(_probe_job_loop())

        await _cloud_run_loop(client, ids, config, engine_by_rid, runtimes, device)
        return 0

    _exit_code = asyncio.run(_amain())
    try:
        from src.kernel.devbox_dns import cleanup_dns_override
        cleanup_dns_override()
    except Exception as _e:
        log.warning(f"DNS override cleanup failed: {_e}")
    if _exit_code != 0:
        sys.exit(_exit_code)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )
    main()
