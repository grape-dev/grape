from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, Optional, Tuple

from src.domains.runtime.engine.no_progress_policy import tier_no_progress_threshold

DEFAULT_TASK_TIMEOUT = 3600.0

AGENT_TIMEOUT_DEFAULTS: Dict[str, float] = {
    "coding": 7200.0,
}

DEFAULT_TIMEOUT_RETRIES = 1

DEFAULT_RETRY_BACKOFF_SEC = 30.0

DEFAULT_NO_PROGRESS_RETRIES = 1

DEFAULT_NO_PROGRESS_ENABLED = True

NO_PROGRESS_FAILURE_PHASE = "stalled"
TIMEOUT_FAILURE_PHASE = "timeout"

DEFAULT_NO_PROGRESS_REPEAT_STEPS = 8

REPEAT_STEP_BUDGET_SECONDS = 120.0

DEFAULT_NO_PROGRESS_REPEAT_WINDOW_SEC = 0

_NO_PROGRESS_TIMEOUT_ENV = "RUNTIME_NO_PROGRESS_TIMEOUT"
_NO_PROGRESS_RETRIES_ENV = "RUNTIME_NO_PROGRESS_RETRIES"
_NO_PROGRESS_ENABLED_ENV = "RUNTIME_NO_PROGRESS_ENABLED"
_NO_PROGRESS_REPEAT_STEPS_ENV = "RUNTIME_NO_PROGRESS_REPEAT_STEPS"
_NO_PROGRESS_REPEAT_WINDOW_ENV = "RUNTIME_NO_PROGRESS_REPEAT_WINDOW"

TIMEOUT_FAIL_SIGNATURE = "timed out after"

_CONFIG_CACHE: Dict[str, Any] = {"path": None, "mtime": None, "data": {}, "loaded_at": 0.0}


def _config_path() -> str:
    env_p = os.environ.get("GRAPE_TASK_TIMEOUT_CONFIG", "")
    if env_p:
        return env_p
    return os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
                            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))),
                        "configs", "task-timeout.json")


def load_timeout_config(path: Optional[str] = None, max_age_sec: float = 5.0) -> Dict[str, Any]:
    p = path or _config_path()
    now = time.monotonic()
    try:
        st = os.stat(p)
        mtime, size = st.st_mtime, st.st_size
    except OSError:
        _CONFIG_CACHE.update({"path": p, "mtime": None, "data": {}, "loaded_at": now})
        return {}
    if (_CONFIG_CACHE.get("path") == p and _CONFIG_CACHE.get("mtime") == (mtime, size)
            and now - _CONFIG_CACHE.get("loaded_at", 0.0) < max_age_sec):
        return _CONFIG_CACHE.get("data") or {}
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    _CONFIG_CACHE.update({"path": p, "mtime": (mtime, size), "data": data, "loaded_at": now})
    return data


def _positive_number(raw: Any) -> Optional[float]:
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    if v != v or v <= 0 or v == float("inf"):
        return None
    return v


def _task_env(task: Dict[str, Any]) -> Dict[str, str]:
    try:
        from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
        env = decrypt_env_extra(task.get("env_extra"),
                                task_id=str(task.get("id") or ""))
        return env if isinstance(env, dict) else {}
    except Exception:
        return {}


def _section_entry(cfg: Dict[str, Any], section: str, key: str) -> Any:
    if not key:
        return None
    sect = cfg.get(section)
    if not isinstance(sect, dict):
        return None
    v = sect.get(key)
    if v is None:
        kl = key.strip().lower()
        for k, kv in sect.items():
            if str(k).strip().lower() == kl:
                v = kv
                break
    return v


def _lookup(cfg: Dict[str, Any], section: str, key: str) -> Optional[float]:
    v = _section_entry(cfg, section, key)
    if isinstance(v, dict):
        v = v.get("timeout")
    return _positive_number(v)


def resolve_task_timeout(task: Dict[str, Any], cfg: Optional[Dict[str, Any]] = None,
                         process_env: Optional[Dict[str, str]] = None
                         ) -> Tuple[float, str]:
    if cfg is None:
        cfg = load_timeout_config()
    env = os.environ if process_env is None else process_env

    tenv = _task_env(task)
    v = _positive_number(tenv.get("RUNTIME_TASK_TIMEOUT"))
    if v is not None:
        return v, "task-env"

    skill = str(task.get("skill") or "").strip()
    repo = str(task.get("repo_key") or "").strip()
    agent = str(task.get("agent_type") or "").strip().lower()

    v = _lookup(cfg, "per_skill", skill)
    if v is not None:
        return v, f"per-skill:{skill}"

    v = _lookup(cfg, "per_repo", repo)
    if v is not None:
        return v, f"per-repo:{repo}"

    v = _lookup(cfg, "agent_defaults", agent) or _positive_number(AGENT_TIMEOUT_DEFAULTS.get(agent))
    if v is not None:
        return v, f"agent-default:{agent}"

    v = _positive_number(env.get("RUNTIME_TASK_TIMEOUT"))
    if v is not None:
        return v, "env:RUNTIME_TASK_TIMEOUT"

    return DEFAULT_TASK_TIMEOUT, "default"


def timeout_retry_count(task: Dict[str, Any], cfg: Optional[Dict[str, Any]] = None) -> int:
    if cfg is None:
        cfg = load_timeout_config()

    def _int(raw: Any) -> Optional[int]:
        try:
            iv = int(float(raw))
        except (TypeError, ValueError):
            return None
        return iv if iv >= 0 else None

    v = _int(_task_env(task).get("RUNTIME_TASK_TIMEOUT_RETRIES"))
    if v is not None:
        return v
    v = _int(cfg.get("timeout_retries"))
    if v is not None:
        return v
    v = _int(os.environ.get("RUNTIME_TASK_TIMEOUT_RETRIES"))
    if v is not None:
        return v
    return DEFAULT_TIMEOUT_RETRIES


def retry_backoff_sec(cfg: Optional[Dict[str, Any]] = None) -> float:
    if cfg is None:
        cfg = load_timeout_config()
    v = _positive_number(cfg.get("retry_backoff_sec"))
    if v is not None:
        v2 = _positive_number(os.environ.get("RUNTIME_TASK_TIMEOUT_RETRY_BACKOFF"))
        if v2 is not None:
            return v2
        return v
    v2 = _positive_number(os.environ.get("RUNTIME_TASK_TIMEOUT_RETRY_BACKOFF"))
    if v2 is not None:
        return v2
    return DEFAULT_RETRY_BACKOFF_SEC




def _flag(raw: Any) -> Optional[bool]:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    if isinstance(raw, str):
        s = raw.strip().lower()
        if s in ("1", "true", "yes", "on"):
            return True
        if s in ("0", "false", "no", "off"):
            return False
    return None


def _non_negative_int(raw: Any) -> Optional[int]:
    try:
        iv = int(float(raw))
    except (TypeError, ValueError):
        return None
    return iv if iv >= 0 else None


def _repeat_steps_value(raw: Any) -> Optional[int]:
    v = _non_negative_int(raw)
    return None if v == 1 else v


def _no_progress_field_from_entry(entry: Any, field: str) -> Any:
    if isinstance(entry, dict):
        return entry.get(field)
    return None


def no_progress_timeout_sec(task: Dict[str, Any], cfg: Optional[Dict[str, Any]] = None
                            ) -> Tuple[float, str]:
    if cfg is None:
        cfg = load_timeout_config()
    tenv = _task_env(task)
    v = _positive_number(tenv.get(_NO_PROGRESS_TIMEOUT_ENV))
    if v is not None:
        return v, "task-env"

    skill = str(task.get("skill") or "").strip()
    repo = str(task.get("repo_key") or "").strip()
    agent = str(task.get("agent_type") or "").strip().lower()
    for section, label, key in (("per_skill", "per-skill", skill),
                                ("per_repo", "per-repo", repo),
                                ("agent_defaults", "agent-default", agent)):
        if not key:
            continue
        entry = _section_entry(cfg, section, key)
        v = _positive_number(_no_progress_field_from_entry(entry, "no_progress_timeout_sec"))
        if v is not None:
            return v, f"{label}:{key}"

    v = _positive_number(cfg.get("no_progress_timeout_sec"))
    if v is not None:
        return v, "config"
    v = _positive_number(os.environ.get(_NO_PROGRESS_TIMEOUT_ENV))
    if v is not None:
        return v, f"env:{_NO_PROGRESS_TIMEOUT_ENV}"
    return tier_no_progress_threshold(task)


def no_progress_retries(task: Dict[str, Any], cfg: Optional[Dict[str, Any]] = None) -> int:
    if cfg is None:
        cfg = load_timeout_config()
    tenv = _task_env(task)
    v = _non_negative_int(tenv.get(_NO_PROGRESS_RETRIES_ENV))
    if v is not None:
        return v

    skill = str(task.get("skill") or "").strip()
    repo = str(task.get("repo_key") or "").strip()
    for section, key in (("per_skill", skill), ("per_repo", repo)):
        entry = _section_entry(cfg, section, key)
        v = _non_negative_int(_no_progress_field_from_entry(entry, "no_progress_retries"))
        if v is not None:
            return v

    v = _non_negative_int(cfg.get("no_progress_retries"))
    if v is not None:
        return v
    v = _non_negative_int(os.environ.get(_NO_PROGRESS_RETRIES_ENV))
    if v is not None:
        return v
    return DEFAULT_NO_PROGRESS_RETRIES


def no_progress_repeat_steps(task: Dict[str, Any], cfg: Optional[Dict[str, Any]] = None) -> int:
    if cfg is None:
        cfg = load_timeout_config()
    tenv = _task_env(task)
    v = _repeat_steps_value(tenv.get(_NO_PROGRESS_REPEAT_STEPS_ENV))
    if v is not None:
        return v

    skill = str(task.get("skill") or "").strip()
    repo = str(task.get("repo_key") or "").strip()
    for section, key in (("per_skill", skill), ("per_repo", repo)):
        entry = _section_entry(cfg, section, key)
        v = _repeat_steps_value(_no_progress_field_from_entry(entry, "no_progress_repeat_steps"))
        if v is not None:
            return v

    v = _repeat_steps_value(cfg.get("no_progress_repeat_steps"))
    if v is not None:
        return v
    v = _repeat_steps_value(os.environ.get(_NO_PROGRESS_REPEAT_STEPS_ENV))
    if v is not None:
        return v
    return DEFAULT_NO_PROGRESS_REPEAT_STEPS


def no_progress_repeat_window_sec(task: Dict[str, Any],
                                  cfg: Optional[Dict[str, Any]] = None) -> int:
    if cfg is None:
        cfg = load_timeout_config()
    tenv = _task_env(task)
    v = _non_negative_int(tenv.get(_NO_PROGRESS_REPEAT_WINDOW_ENV))
    if v is not None:
        return v

    skill = str(task.get("skill") or "").strip()
    repo = str(task.get("repo_key") or "").strip()
    for section, key in (("per_skill", skill), ("per_repo", repo)):
        entry = _section_entry(cfg, section, key)
        v = _non_negative_int(_no_progress_field_from_entry(entry, "no_progress_repeat_window_sec"))
        if v is not None:
            return v

    v = _non_negative_int(cfg.get("no_progress_repeat_window_sec"))
    if v is not None:
        return v
    v = _non_negative_int(os.environ.get(_NO_PROGRESS_REPEAT_WINDOW_ENV))
    if v is not None:
        return v
    return DEFAULT_NO_PROGRESS_REPEAT_WINDOW_SEC


def no_progress_enabled(task: Dict[str, Any], cfg: Optional[Dict[str, Any]] = None) -> bool:
    if cfg is None:
        cfg = load_timeout_config()
    tenv = _task_env(task)
    v = _flag(tenv.get(_NO_PROGRESS_ENABLED_ENV))
    if v is not None:
        return v

    skill = str(task.get("skill") or "").strip()
    repo = str(task.get("repo_key") or "").strip()
    for section, key in (("per_skill", skill), ("per_repo", repo)):
        entry = _section_entry(cfg, section, key)
        v = _flag(_no_progress_field_from_entry(entry, "no_progress_enabled"))
        if v is not None:
            return v

    v = _flag(cfg.get("no_progress_enabled"))
    if v is not None:
        return v
    v = _flag(os.environ.get(_NO_PROGRESS_ENABLED_ENV))
    if v is not None:
        return v
    return DEFAULT_NO_PROGRESS_ENABLED
