from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone

from src.kernel.config import log

LLM_NOT_CONFIGURED = "LLM_NOT_CONFIGURED"

REASON_NO_SYSTEM = "no_system_credential"
REASON_NO_USER = "no_user_credential"
REASON_NO_REPO = "no_repo_credential"

MODE_GLOBAL = "global"
MODE_REPO = "repo"
MODE_USER = "user"

_REQUIRED_CONFIG = {MODE_GLOBAL: "system", MODE_REPO: "repo", MODE_USER: "user"}
_REASON_BY_MODE = {MODE_GLOBAL: REASON_NO_SYSTEM, MODE_REPO: REASON_NO_REPO,
                   MODE_USER: REASON_NO_USER}

BLOCKED_REASON_SCHEMA = "grape.blocked_reason.v1"
BLOCKED_KIND_MISSING_CONFIG = "missing_config"

_MAX_ERROR_ENTRIES = 5

_GATE_LOG_INTERVAL_SEC = max(0.0, float(os.environ.get(
    "GRAPE_LLM_GATE_LOG_INTERVAL_SEC", "300") or "300"))
_GATE_LOG_CACHE_MAX = 4096
_GATE_LOG_CACHE: dict[tuple, float] = {}
_GATE_LOG_LOCK = threading.Lock()


def normalize_mode(mode: str) -> str:
    m = str(mode or "").strip().lower()
    if m in ("global", "system"):
        return MODE_GLOBAL
    if m == "repo":
        return MODE_REPO
    return MODE_USER


def _engine_key(engine_type: str) -> str:
    return str(engine_type or "").strip() or "common"


def _system_exists(engine_type: str, cache: dict | None = None) -> bool:
    et = str(engine_type or "").strip()
    key = ("sys", et)
    if cache is not None and key in cache:
        return cache[key]
    from src.domains.runtime.agents.sandbox.llm_cred_selector import (
        system_credential_exists,
    )
    ok = system_credential_exists(et)
    if cache is not None:
        cache[key] = ok
    return ok


def _user_exists(user_id, engine_type: str, any_user: bool = False,
                 cache: dict | None = None) -> bool:
    key = ("user", str(user_id if user_id is not None else 0), str(engine_type or ""),
           bool(any_user))
    if cache is not None and key in cache:
        return cache[key]
    from src.domains.runtime.agents.sandbox.llm_cred_selector import (
        user_credential_exists,
    )
    ok = user_credential_exists(user_id, engine_type or "common", any_user=any_user)
    if cache is not None:
        cache[key] = ok
    return ok


def _repo_exists(repo_key: str, engine_type: str, cache: dict | None = None) -> bool:
    key = ("repo", str(repo_key or ""), str(engine_type or ""))
    if cache is not None and key in cache:
        return cache[key]
    from src.domains.runtime.agents.sandbox.llm_cred_selector import (
        repo_credential_exists,
    )
    ok = repo_credential_exists(repo_key, engine_type or "common")
    if cache is not None:
        cache[key] = ok
    return ok


def llm_available_for_task(cursor, user_id, engine_type: str = "",
                           mode: str = "user", repo_key: str = "",
                           cache: dict | None = None) -> tuple:
    m = normalize_mode(mode)
    et = str(engine_type or "").strip()
    rk = str(repo_key or "").strip()
    key = ("llm", m, str(user_id if user_id is not None else 0), et, rk)
    if cache is not None and key in cache:
        return cache[key]

    if m == MODE_GLOBAL:
        result = ((True, "", "system") if _system_exists(et, cache)
                  else (False, REASON_NO_SYSTEM, ""))
    elif m == MODE_REPO:
        ok = False
        if rk:
            if et and _repo_exists(rk, et, cache):
                ok = True
            if not ok and _repo_exists(rk, "common", cache):
                ok = True
        result = (True, "", "repo") if ok else (False, REASON_NO_REPO, "")
    else:
        source = ""
        if et and _user_exists(user_id, et, cache=cache):
            source = "user"
        if not source and _user_exists(user_id, "common", cache=cache):
            source = "user"
        if not source and _system_exists(et, cache):
            source = "system"
        if not source and et and _user_exists(0, et, any_user=True, cache=cache):
            source = "user"
        if not source and _user_exists(0, "common", any_user=True, cache=cache):
            source = "user"
        result = (True, "", source) if source else (False, REASON_NO_USER, "")

    if cache is not None:
        cache[key] = result
    return result


def resolve_llm_scope(cursor, runtime_id, task_repo_key: str = "",
                      cache: dict | None = None) -> dict:
    rid = int(runtime_id or 0)
    ckey = ("scope", rid, str(task_repo_key or ""))
    if cache is not None and ckey in cache:
        return cache[ckey]
    out = {"mode": MODE_USER, "repo_key": "", "engine_type": "", "provider_id": ""}
    try:
        cursor.execute("SELECT COALESCE(runtime_info,'{}') FROM agent_runtimes WHERE id=?",
                       (rid,))
        row = cursor.fetchone()
        raw = (row[0] if row else "") or "{}"
        try:
            ri = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except (ValueError, TypeError):
            ri = {}
        if isinstance(ri, dict):
            out["engine_type"] = str(ri.get("engine_type") or "")
            out["provider_id"] = str(ri.get("provider_id") or "")
    except Exception as exc:
        log.debug(f"llm_availability: runtime_info read failed runtime={rid}: {exc}")
    if not out["provider_id"]:
        if cache is not None:
            cache[ckey] = out
        return out
    cred_id = 0
    try:
        from src.domains.contracts import sandbox_control as _sc
        cred_id = int(_sc.sandbox_provider_credential_id(out["provider_id"]) or 0)
    except Exception as exc:
        log.debug(f"llm_availability: provider credential resolve failed "
                  f"provider={out['provider_id']}: {exc}")
        cred_id = 0
    if cred_id:
        try:
            cursor.execute("SELECT scope, repo_key FROM runtime_credentials WHERE id=?",
                           (cred_id,))
            srow = cursor.fetchone()
        except Exception as exc:
            log.debug(f"llm_availability: credential scope read failed cid={cred_id}: {exc}")
            srow = None
        scope = str((srow[0] if srow else "") or "").strip()
        if scope in (MODE_GLOBAL, MODE_REPO):
            out["mode"] = scope
            out["repo_key"] = str(task_repo_key or ((srow[1] if srow else "") or ""))
    if cache is not None:
        cache[ckey] = out
    return out


def _runtime_type(cursor, runtime_id, cache: dict | None = None) -> str:
    rid = int(runtime_id or 0)
    key = ("rt", rid)
    if cache is not None and key in cache:
        return cache[key]
    rt = ""
    try:
        cursor.execute("SELECT COALESCE(runtime_type,'') FROM agent_runtimes WHERE id=?",
                       (rid,))
        row = cursor.fetchone()
        rt = str((row[0] if row else "") or "").strip().lower()
    except Exception as exc:
        log.debug(f"llm_availability: runtime_type read failed runtime={rid}: {exc}")
    if cache is not None:
        cache[key] = rt
    return rt


def task_requires_llm_env(cursor, runtime_id, cache: dict | None = None) -> bool:
    rt = _runtime_type(cursor, runtime_id, cache)
    try:
        from src.domains.runtime.engine.provider_check import _is_managed_runtime
        if _is_managed_runtime(rt):
            return True
    except Exception as exc:
        log.debug(f"llm_availability: managed runtime check failed: {exc}")
    ctx = resolve_llm_scope(cursor, runtime_id, cache=cache)
    return bool(ctx.get("provider_id"))


















_LLM_GATE_TTL_SEC = max(0.0, float(os.environ.get("LLM_GATE_CACHE_TTL_SEC", "30") or "30"))
_GATE_DECISION_CACHE: dict = {}
_GATE_DECISION_LOCK = threading.Lock()
_GATE_DECISION_MAX = 4096
