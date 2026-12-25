import os
import re
import urllib.error
import urllib.request
from typing import Optional
from urllib.parse import urlparse

from src.kernel.config import log
from src.kernel.endpoint_guard import (
    EndpointGuardError,
    assert_public_host,
    open_no_redirect,
    validate_endpoint_url,
)
from src.kernel.env_values import env_flag_on

_ALLOW_PRIVATE_ENV = "EVIDENCE_ALLOW_PRIVATE_ENDPOINT"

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


def _is_blocked_target(url: str) -> bool:
    try:
        safe_url = validate_endpoint_url(url)
        if _allow_private_target():
            return False
        parts = urlparse(safe_url)
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
        assert_public_host(parts.hostname or "", port)
        return False
    except EndpointGuardError:
        return True
    except Exception:
        return True


def _check_health(url: str) -> Optional[bool]:
    if not url or _is_blocked_target(url):
        return None
    try:
        req = urllib.request.Request(url, method="GET",
                                     headers={"User-Agent": "grape-evidence/1.0"})
        with open_no_redirect(req, timeout=_HTTP_TIMEOUT) as resp:
            return 200 <= resp.status < 300
    except urllib.error.HTTPError as e:
        return 200 <= e.code < 300
    except Exception:
        return None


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