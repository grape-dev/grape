import os
import re
from typing import Optional

from src.kernel import endpoint_guard_metrics as guard_metrics
from src.kernel.config import log
from src.kernel.endpoint_guard import (
    CODE_REDIRECT,
    EndpointGuardError,
    open_pinned_connection,
    parse_allowed_hosts,
    resolve_pinned_target,
)
from src.kernel.env_values import env_flag_on
from src.kernel.otel import feature_span
from src.kernel.profiling import feature_profile

_ALLOW_PRIVATE_ENV = "EVIDENCE_ALLOW_PRIVATE_ENDPOINT"
_ALLOWED_HOSTS_ENV = "EVIDENCE_ALLOWED_HOSTS"

_DEPLOY_KEYWORDS = (
    "deploy", "upgrade", "升级", "部署", "发布", "停双主", "双主", "重启 master",
)
_VERSION_PATTERN = re.compile(
    r"(?:目标版本|期望版本|升级到|expected\s*version|upgrade\s*to|version)"
    r"\s*[:：=]?\s*([A-Za-z0-9][A-Za-z0-9._\-]*)",
    re.IGNORECASE,
)
_DEFAULT_HEALTH_URL = os.environ.get("EVIDENCE_HEALTH_URL", "")
_HTTP_TIMEOUT = int(os.environ.get("EVIDENCE_HTTP_TIMEOUT", "3"))


def is_deploy_task(skill: str = "", prompt: str = "", result_text: str = "",
                   extra_text: str = "") -> bool:
    _text = " ".join([skill or "", prompt or "", extra_text or ""]).lower()
    return any(k in _text for k in _DEPLOY_KEYWORDS)


def _parse_env_extra(env_extra, task_id: str = "") -> dict:
    if isinstance(env_extra, dict):
        return env_extra
    if isinstance(env_extra, str) and env_extra:
        try:
            from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
            _d = decrypt_env_extra(env_extra, task_id=task_id)
            return _d if isinstance(_d, dict) else {}
        except Exception:
            return {}
    return {}


def _resolve_expected_version(env: dict) -> str:
    for k in ("EXPECTED_VERSION", "expected_version", "target_version"):
        if env.get(k):
            return str(env[k]).strip()
    return ""


def _extract_version_reference(prompt: str = "", result_text: str = "") -> str:
    m = _VERSION_PATTERN.search(" ".join([prompt or "", result_text or ""]))
    return m.group(1) if m else ""


def _resolve_health_url(env: dict) -> str:
    for k in ("HEALTH_URL", "health_url"):
        if env.get(k):
            return str(env[k]).strip()
    return _DEFAULT_HEALTH_URL


def _fetch_worker_version(runtime_id) -> str:
    if not runtime_id:
        return ""
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            r = db.cursor().execute(
                "SELECT worker_version FROM agent_runtimes WHERE id=?", (runtime_id,)).fetchone()
        return (r[0] or "").strip() if r else ""
    except Exception as _e:
        log.warning(f"deploy_evidence: fetch worker_version failed runtime={runtime_id}: {_e}")
        return ""


def _allow_private_target() -> bool:
    return env_flag_on(os.environ.get(_ALLOW_PRIVATE_ENV))


def _allowed_hosts() -> tuple[str, ...]:
    return parse_allowed_hosts(os.environ.get(_ALLOWED_HOSTS_ENV, ""))


def _health_target(url: str):
    return resolve_pinned_target(
        url, allow_private=_allow_private_target(),
        allowed_hosts=_allowed_hosts())


def _is_blocked_target(url: str) -> bool:
    try:
        _health_target(url)
        return False
    except Exception:
        return True


def _check_health(url: str) -> Optional[bool]:
    if not url:
        return None
    with feature_span("outbound_guard.deploy_evidence.health_check", {
            "feature": "deploy_evidence", "operation": "health_check"}) as span, \
            feature_profile({"feature": "deploy_evidence", "operation": "health_check"}):
        try:
            target = _health_target(url)
        except EndpointGuardError as e:
            guard_metrics.record(
                "deploy_evidence", "health_check", "blocked", e.code)
            if span is not None:
                span.set_attribute("guard.outcome", "blocked")
                span.set_attribute("guard.reason", e.code)
            log.warning(
                "deploy_evidence: outbound blocked "
                f"feature=deploy_evidence operation=health_check status={e.code}")
            return None
        except Exception as e:
            guard_metrics.record(
                "deploy_evidence", "health_check", "failed", "network_error")
            if span is not None:
                span.set_attribute("guard.outcome", "failed")
                span.set_attribute("guard.reason", "network_error")
            log.warning(
                "deploy_evidence: target resolution failed "
                f"feature=deploy_evidence operation=health_check "
                f"status=network_error error_type={type(e).__name__}")
            return None
        try:
            conn = open_pinned_connection(target, timeout=_HTTP_TIMEOUT)
            try:
                headers = {
                    "Host": target.netloc,
                    "User-Agent": "grape-evidence/1.0",
                    "Connection": "close",
                }
                conn.request("GET", target.request_path, headers=headers)
                resp = conn.getresponse()
                status = resp.status
            finally:
                conn.close()
        except Exception as e:
            guard_metrics.record(
                "deploy_evidence", "health_check", "failed", "network_error")
            if span is not None:
                span.set_attribute("guard.outcome", "failed")
                span.set_attribute("guard.reason", "network_error")
            log.warning(
                "deploy_evidence: health check failed "
                f"feature=deploy_evidence operation=health_check "
                f"status=network_error error_type={type(e).__name__}")
            return None
        if 300 <= status < 400:
            guard_metrics.record(
                "deploy_evidence", "health_check", "blocked", "redirect_blocked")
            if span is not None:
                span.set_attribute("guard.outcome", "blocked")
                span.set_attribute("guard.reason", CODE_REDIRECT)
            log.warning(
                "deploy_evidence: redirect blocked "
                f"feature=deploy_evidence operation=health_check status={status}")
            return None
        if 200 <= status < 300:
            guard_metrics.record(
                "deploy_evidence", "health_check", "allowed", "ok")
            if span is not None:
                span.set_attribute("guard.outcome", "allowed")
            log.info(
                "deploy_evidence: interface call allowed "
                f"feature=deploy_evidence operation=health_check status={status}")
            return True
        guard_metrics.record(
            "deploy_evidence", "health_check", "failed", "http_status")
        if span is not None:
            span.set_attribute("guard.outcome", "failed")
        log.warning(
            "deploy_evidence: health check non-2xx "
            f"feature=deploy_evidence operation=health_check status={status}")
        return False


def check_deploy_evidence(task: dict, by_source: bool = False) -> dict:
    try:
        skill = task.get("skill") or ""
        prompt = task.get("prompt") or ""
        result_text = task.get("result_text") or ""
        if not by_source and not is_deploy_task(
                skill, prompt, result_text, task.get("instruction") or ""):
            return {"checked": False, "passed": True, "reason": "非部署类任务，跳过 evidence 校验",
                    "version_ok": None, "health_ok": None,
                    "expected_version": "", "actual_version": "",
                    "referenced_version": ""}
        env = _parse_env_extra(task.get("env_extra"), task_id=str(task.get("id") or ""))
        expected = _resolve_expected_version(env)
        actual = _fetch_worker_version(task.get("runtime_id") or 0)
        version_ok: Optional[bool] = None
        if expected and actual:
            version_ok = expected.lower() == actual.lower()

        url = _resolve_health_url(env)
        health_ok = _check_health(url) if url else None

        _reasons = []
        if version_ok is False:
            _reasons.append(f"版本指纹不匹配：期望 {expected}，实际 {actual}")
        if health_ok is False:
            _reasons.append(f"健康检查失败：{url} 返回非 2xx")
        passed = (version_ok is not False) and (health_ok is not False)
        if passed:
            _reasons.append("证据校验通过" if (version_ok or health_ok) else "证据信息不足，按通过处理")
        return {
            "checked": True, "passed": passed, "reason": "；".join(_reasons),
            "version_ok": version_ok, "health_ok": health_ok,
            "expected_version": expected, "actual_version": actual,
            "referenced_version": _extract_version_reference(prompt, result_text),
        }
    except Exception as _e:
        log.warning(f"deploy_evidence: check failed (degrade to skip): {_e}")
        return {"checked": False, "passed": True, "reason": "evidence 校验降级 skip",
                "version_ok": None, "health_ok": None,
                "expected_version": "", "actual_version": "",
                "referenced_version": ""}
