import logging
import os
import time

from fastapi import APIRouter

from src.api.code_version import current_code_version
from src.api.contract_versioning import CONTRACT_VERSION
from src.api.health_capabilities import resolve_capabilities

log = logging.getLogger(__name__)

router = APIRouter()

def _env_number(name: str, default, cast):
    _raw = (os.environ.get(name) or "").strip()
    if not _raw:
        return default
    try:
        _v = cast(_raw)
    except (TypeError, ValueError):
        log.warning(f"ignoring invalid {name}={_raw!r}, fallback to {default}")
        return default
    return _v if _v > 0 else default

_SKILL_CONSISTENCY_CACHE: dict = {}
_SKILL_CONSISTENCY_TTL = _env_number("GRAPE_SKILL_CONSISTENCY_TTL", 60.0, float)


def _skill_consistency_aggregate_cached(days: int = 7):
    _ck = int(days)
    _hit = _SKILL_CONSISTENCY_CACHE.get(_ck)
    if _SKILL_CONSISTENCY_TTL > 0 and _hit and _hit[0] > time.time():
        return _hit[1]
    from src.domains.runtime.public import aggregate_skill_consistency
    out = aggregate_skill_consistency(days)
    if _SKILL_CONSISTENCY_TTL > 0 and isinstance(out, dict):
        _SKILL_CONSISTENCY_CACHE[_ck] = (time.time() + _SKILL_CONSISTENCY_TTL, out)
    return out


@router.get("/api/health")
def health():
    from src.kernel.agent_roles import alias_hit_snapshot

    alias_hits = alias_hit_snapshot()

    base = ""
    base_configured = True
    base_warning = ""
    browser_url = ""
    worker_url = ""
    business_url = ""
    split_warning = ""
    try:
        from src.domains.mgmt.public import (get_server_base_url, is_server_base_url_configured,
                                 get_server_base_url_warning,
                                 get_browser_callback_url, get_worker_connect_url,
                                 get_business_api_url, get_url_split_warning)
        base = get_server_base_url() or ""
        base_configured = is_server_base_url_configured()
        base_warning = get_server_base_url_warning() if not base_configured else ""
        browser_url = get_browser_callback_url() or ""
        worker_url = get_worker_connect_url() or ""
        business_url = get_business_api_url() or ""
        split_warning = get_url_split_warning()
    except Exception:
        base = ""
        base_configured = False
        base_warning = "server_base_url 检查失败，请查看服务端日志"
        browser_url = ""
        worker_url = ""
        business_url = ""
        split_warning = ""

    agent_runtime_status = "unknown"
    try:
        from src.domains.runtime.public import agent_runtime_health_snapshot_any
        ready_row, runtime_total = agent_runtime_health_snapshot_any()
        if ready_row:
            agent_runtime_status = "online"
        else:
            agent_runtime_status = "missing" if runtime_total == 0 else "unhealthy"
    except Exception as _e:
        log.debug(f"agent runtime health snapshot failed: {_e}")

    skill_consistency = {"status": "unknown", "refused_recent": 0, "detail": ""}
    try:
        _sk = _skill_consistency_aggregate_cached()
        skill_consistency = {"status": _sk.get("status", "unknown"),
                             "refused_recent": int(_sk.get("refused_recent") or 0),
                             "detail": _sk.get("detail", "")}
    except Exception:
        skill_consistency["detail"] = "skill consistency aggregate check failed"

    engine = {
        "engine_configured": None,
        "engine_provider": "",
        "engine_base_host": "",
        "engine_probe_ok": None,
        "engine_models": 0,
        "engine_default_model": "",
        "engine_error": "",
        "engine_checked_at": "",
    }
    try:
        import json as _json
        import os as _os
        _cands = [
            _os.environ.get("ENGINE_STATUS_FILE") or "",
            _os.path.join(_os.environ.get("DEVOPS_DATA_DIR") or "/app/data", "engine-status.json"),
        ]
        for _p in _cands:
            if _p and _os.path.exists(_p):
                with open(_p, encoding="utf-8") as _f:
                    _d = _json.load(_f) or {}
                engine["engine_configured"] = bool(_d.get("configured"))
                engine["engine_provider"] = str(_d.get("provider") or "")
                _raw_base = str(_d.get("base_url") or "")
                try:
                    from urllib.parse import urlsplit as _urlsplit
                    engine["engine_base_host"] = str(_urlsplit(_raw_base).hostname or "")
                except Exception:
                    engine["engine_base_host"] = ""
                engine["engine_probe_ok"] = _d.get("probe_ok")
                engine["engine_models"] = int(_d.get("models") or 0)
                engine["engine_default_model"] = str(_d.get("default_model") or "")
                engine["engine_error"] = str(_d.get("error") or "")
                engine["engine_checked_at"] = str(_d.get("checked_at") or "")
                break
    except Exception as _e:
        log.debug(f"engine status read failed: {_e}")

    return {
        "server": "ok",
        "server_base_url": base,
        "server_base_url_configured": base_configured,
        "server_base_url_warning": base_warning,
        "browser_callback_url": browser_url,
        "worker_connect_url": worker_url,
        "task_business_api_url": business_url,
        "url_split_warning": split_warning,
        "agent_runtime": agent_runtime_status,
        "skill_consistency": skill_consistency,
        "version": CONTRACT_VERSION,
        "code_version": current_code_version(),
        "capabilities": resolve_capabilities(),
        "agent_roles_alias_hits": alias_hits,
        "agent_roles_alias_total": sum(alias_hits.values()),

        **engine,
    }
