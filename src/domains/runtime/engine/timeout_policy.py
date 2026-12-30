from __future__ import annotations

import math
import os
import re
import subprocess
import threading
import time
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Dict, Optional, Tuple

DEFAULT_SILENT_WINDOW_SECONDS = 600.0
DEFAULT_TASK_TIMEOUT_SECONDS = 1800.0
DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 30.0
MIN_HEARTBEAT_INTERVAL_SECONDS = 10.0
MAX_HEARTBEAT_INTERVAL_SECONDS = 120.0
STALE_HEARTBEAT_MULTIPLIER = 3.0
PROGRESS_INFLIGHT_FACTOR = 3.0

TIER_MULTIPLIERS: Dict[str, float] = {
    "standard": 1.0,
    "long": 2.0,
    "xlong": 3.0,
    "max": 4.0,
}

_NAME_TIER_DEFAULTS: Dict[str, str] = {
    "coding": "max",
    "coding-cli": "max",
    "coding-cli-1": "max",
    "qa": "long",
    "qa-cli": "long",
    "sre": "long",
    "issue": "long",
    "issue-cli": "long",
    "vod": "long",
    "vod-cli": "long",
}

DEFAULT_TOTAL_BUDGET_MULTIPLIER = 2.0
DEFAULT_TOTAL_BUDGET_CAP_MULTIPLIER = 4.0
DEFAULT_PROGRESS_POLL_INTERVAL_SECONDS = 30.0

QA_ACTION_REVIEW = "review"
QA_ACTION_READBACK = "readback"
QA_ACTION_COMMENT = "comment"
QA_ACTIONS = frozenset({QA_ACTION_REVIEW, QA_ACTION_READBACK, QA_ACTION_COMMENT})
QA_ACTION_TIERS: Dict[str, str] = {
    QA_ACTION_REVIEW: "long",
    QA_ACTION_READBACK: "long",
    QA_ACTION_COMMENT: "standard",
}
_ENV_QA_NODE_ACTION = "RUNTIME_QA_NODE_ACTION"
_ENV_QA_ACTION = "RUNTIME_QA_ACTION"

_QA_REVIEW_EVENTS = frozenset({
    "pull_request_opened", "pull_request_updated", "pull_request_review",
    "pull_request_merged", "pull_request_synchronize",
})
_QA_COMMENT_EVENTS = frozenset({"issue_comment", "note_hook_pr"})


def normalize_qa_action(value: Any) -> str:
    v = str(value or "").strip().lower().replace("-", "_")
    aliases = {
        "pr_review": QA_ACTION_REVIEW,
        "pr": QA_ACTION_REVIEW,
        "read_back": QA_ACTION_READBACK,
        "comment_reply": QA_ACTION_COMMENT,
    }
    v = aliases.get(v, v)
    return v if v in QA_ACTIONS else ""


def classify_qa_action(event_type: Any = "", payload: Any = None,
                       explicit: Any = "") -> str:
    act = normalize_qa_action(explicit)
    if act:
        return act
    data = payload if isinstance(payload, dict) else {}
    act = normalize_qa_action(data.get("qa_action") or data.get("node_action"))
    if act:
        return act
    evt = str(event_type or "").strip().lower()
    if evt in _QA_REVIEW_EVENTS:
        return QA_ACTION_REVIEW
    if evt in _QA_COMMENT_EVENTS:
        return QA_ACTION_COMMENT
    if evt in ("a2a_event", "cross_scene_handoff"):
        ctx = str(data.get("context") or data.get("summary") or "").lower()
        if any(k in ctx for k in ("审查", "复审", "review")):
            return QA_ACTION_REVIEW
        if any(k in ctx for k in ("评论", "回复", "comment")):
            return QA_ACTION_COMMENT
        if data.get("pr_number"):
            return QA_ACTION_REVIEW
        return QA_ACTION_READBACK
    if evt:
        return QA_ACTION_READBACK
    return ""


def qa_action_tier(task: Optional[Dict[str, Any]] = None,
                   task_env: Optional[Dict[str, str]] = None) -> str:
    if not isinstance(task, dict):
        return ""
    agent = str(task.get("agent_type") or "").strip().lower()
    skill = str(task.get("skill") or "").strip().lower()
    if agent != "qa" and not (skill == "qa" or skill.startswith("qa-")):
        return ""
    tenv = task_env if task_env is not None else _task_env(task)
    for key in (_ENV_QA_NODE_ACTION, _ENV_QA_ACTION):
        act = normalize_qa_action(tenv.get(key))
        if act:
            return act
    act = normalize_qa_action(task.get("qa_action") or task.get("node_action"))
    if act:
        return act
    return classify_qa_action(task.get("event_type"), task)


TIMEOUT_SNAPSHOT_KEYS = (
    "last_effective_progress_at", "completed_nodes",
    "renewal_count", "renewal_cap", "renewed_task_timeout",
    "elapsed_sec",
)
TIMEOUT_SNAPSHOT_NUMERIC_KEYS = (
    "renewal_count", "renewal_cap", "renewed_task_timeout",
    "elapsed_sec",
)


def tier_max_task_timeout() -> float:
    return float(DEFAULT_TASK_TIMEOUT_SECONDS) * max(TIER_MULTIPLIERS.values())


def resolve_renewal(policy: Optional[Dict[str, Any]],
                    last_progress_elapsed: Any = None) -> Dict[str, Any]:
    p = policy if isinstance(policy, dict) else {}
    try:
        base = float(p.get("task_timeout") or DEFAULT_TASK_TIMEOUT_SECONDS)
    except (TypeError, ValueError):
        base = DEFAULT_TASK_TIMEOUT_SECONDS
    try:
        step = float(p.get("silent_window") or DEFAULT_SILENT_WINDOW_SECONDS)
    except (TypeError, ValueError):
        step = DEFAULT_SILENT_WINDOW_SECONDS
    if step <= 0:
        step = DEFAULT_SILENT_WINDOW_SECONDS
    try:
        cap = float(p.get("renewal_cap") or tier_max_task_timeout())
    except (TypeError, ValueError):
        cap = tier_max_task_timeout()
    cap = max(cap, base)
    try:
        last = None if last_progress_elapsed is None else float(last_progress_elapsed)
    except (TypeError, ValueError):
        last = None
    deadline = base
    if last is not None and last >= 0:
        deadline = min(cap, max(base, last + step))
    count = 0 if deadline <= base else max(1, int(math.ceil((deadline - base) / step)))
    return {
        "renewal_count": count,
        "renewal_cap": cap,
        "renewed_task_timeout": deadline,
    }

ROOT_CAUSE_TIMEOUT = "timeout"
ROOT_CAUSE_NO_PROGRESS_HEARTBEAT_ALIVE = "no_progress_heartbeat_alive"
ROOT_CAUSE_ENGINE_DEATH = "engine_death"
ROOT_CAUSE_WORKER_DEATH = "worker_death"

ROOT_CAUSES = frozenset({
    ROOT_CAUSE_TIMEOUT,
    ROOT_CAUSE_NO_PROGRESS_HEARTBEAT_ALIVE,
    ROOT_CAUSE_ENGINE_DEATH,
    ROOT_CAUSE_WORKER_DEATH,
})


def normalize_root_cause(value: Any) -> str:
    v = str(value or "").strip().lower()
    return v if v in ROOT_CAUSES else ""


def root_cause_for_no_progress(*, heartbeat_alive: bool,
                               runtime_heartbeat_age: Optional[float] = None,
                               heartbeat_window: Optional[float] = None) -> str:
    if heartbeat_alive:
        return ROOT_CAUSE_NO_PROGRESS_HEARTBEAT_ALIVE
    if runtime_heartbeat_age is None:
        return ROOT_CAUSE_ENGINE_DEATH
    _win = _positive_float(heartbeat_window) or DEFAULT_SILENT_WINDOW_SECONDS
    if float(runtime_heartbeat_age) >= float(_win):
        return ROOT_CAUSE_WORKER_DEATH
    return ROOT_CAUSE_ENGINE_DEATH

SKILL_TIERS: Mapping[str, str] = MappingProxyType(_NAME_TIER_DEFAULTS)
AGENT_TIER_DEFAULTS: Mapping[str, str] = SKILL_TIERS

_SRC_TASK_ENV = "task-env"
_SRC_ENV = "env"
_SRC_RESOLVED = "resolved"
_OVERRIDE_EPS = 0.5

_ENV_SILENT_WINDOW = "AGENT_SILENT_WINDOW"
_ENV_TASK_TIMEOUT = "RUNTIME_TASK_TIMEOUT"
_ENV_HEARTBEAT_INTERVAL = "RUNTIME_HEARTBEAT_INTERVAL"
_ENV_TIER = "RUNTIME_TIMEOUT_TIER"
_ENV_STALE_WINDOW = "RUNTIME_STALE_WINDOW"
_ENV_EXTEND_CAP = "AGENT_SILENT_EXTEND_CAP"
_ENV_EXTEND_LIMIT = "AGENT_SILENT_LIMIT"
_ENV_TOTAL_BUDGET_TASK = "RUNTIME_TASK_TOTAL_BUDGET"
_ENV_TOTAL_BUDGET = "RUNTIME_TOTAL_BUDGET"
_ENV_PROGRESS_POLL = "RUNTIME_PROGRESS_POLL_INTERVAL"

HEARTBEAT_ENFORCE_AFTER_ENV = "HEARTBEAT_ENFORCE_AFTER"


def _positive_float(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    try:
        v = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if v != v or v <= 0 or v == float("inf"):
        return None
    return v


# 公共归一化别名：跨模块消费显式超时/静默窗口时不再引私有 _positive_float。
normalize_positive_float = _positive_float


def _task_env(task: Optional[Dict[str, Any]]) -> Dict[str, str]:
    if not isinstance(task, dict):
        return {}
    env = task.get("env")
    if isinstance(env, dict):
        return {str(k): str(v) for k, v in env.items() if v is not None}
    try:
        from src.domains.runtime.engine.task_timeout import _task_env as _tt_task_env
        return {str(k): str(v) for k, v in (_tt_task_env(task) or {}).items()}
    except Exception:
        return {}


def _lookup_section(cfg: Dict[str, Any], section: str, key: str) -> Any:
    if not key or not isinstance(cfg, dict):
        return None
    sect = cfg.get(section)
    if not isinstance(sect, dict):
        return None
    if key in sect:
        return sect[key]
    kl = key.strip().lower()
    for k, v in sect.items():
        if str(k).strip().lower() == kl:
            return v
    return None


def _section_timeout(cfg: Dict[str, Any], section: str, key: str) -> Optional[float]:
    raw = _lookup_section(cfg, section, key)
    if isinstance(raw, dict):
        raw = raw.get("timeout")
    return _positive_float(raw)


def normalize_tier(name: Any) -> str:
    t = str(name or "").strip().lower()
    return t if t in TIER_MULTIPLIERS else ""


def match_skill_tier(skill: Any) -> str:
    s = str(skill or "").strip().lower()
    if not s:
        return ""
    if s in SKILL_TIERS:
        return s
    best = ""
    for key in SKILL_TIERS:
        if s.startswith(key + "-") and len(key) > len(best):
            best = key
    return best


def resolve_tier(task: Optional[Dict[str, Any]] = None,
                 cfg: Optional[Dict[str, Any]] = None,
                 env: Optional[Dict[str, str]] = None) -> Tuple[str, str]:
    tenv = _task_env(task)
    proc_env = os.environ if env is None else env
    if cfg is None:
        try:
            from src.domains.runtime.engine.task_timeout import load_timeout_config
            cfg = load_timeout_config()
        except Exception:
            cfg = {}

    v = normalize_tier(tenv.get(_ENV_TIER))
    if v:
        return v, "task-env"

    _qa_action = qa_action_tier(task, tenv)
    if _qa_action:
        return QA_ACTION_TIERS[_qa_action], f"qa-action:{_qa_action}"

    skill = str((task or {}).get("skill") or "").strip().lower()
    tier_key = match_skill_tier(skill)
    if tier_key:
        src = f"skill:{skill}" if tier_key == skill else f"skill-prefix:{tier_key}"
        return SKILL_TIERS[tier_key], src
    v = normalize_tier(_lookup_section(cfg, "per_skill_tier", skill))
    if v:
        return v, f"skill-config:{skill}"

    scene = str((task or {}).get("scene_id") or "").strip()
    if scene:
        v = normalize_tier(_lookup_section(cfg, "per_scene_tier", scene))
        if v:
            return v, f"scene:{scene}"
    repo = str((task or {}).get("repo_key") or "").strip()
    if repo:
        v = normalize_tier(_lookup_section(cfg, "per_repo_tier", repo))
        if v:
            return v, f"repo:{repo}"

    agent = str((task or {}).get("agent_type") or "").strip().lower()
    if agent and agent in AGENT_TIER_DEFAULTS:
        return AGENT_TIER_DEFAULTS[agent], f"agent:{agent}"

    v = normalize_tier(proc_env.get(_ENV_TIER))
    if v:
        return v, "env"
    return "standard", "default"


def derive_heartbeat_interval(silent_window: float,
                              requested: Any = None) -> float:
    try:
        win = float(silent_window)
    except (TypeError, ValueError):
        win = DEFAULT_SILENT_WINDOW_SECONDS
    if win <= 0:
        win = DEFAULT_SILENT_WINDOW_SECONDS
    want = _positive_float(requested)
    interval = want if want is not None else DEFAULT_HEARTBEAT_INTERVAL_SECONDS
    interval = max(MIN_HEARTBEAT_INTERVAL_SECONDS,
                   min(MAX_HEARTBEAT_INTERVAL_SECONDS, interval))
    tenth = win / 10.0
    if tenth <= 0:
        return interval
    return min(interval, tenth)


def derive_stale_window(heartbeat_interval: float) -> float:
    hb = _positive_float(heartbeat_interval) or DEFAULT_HEARTBEAT_INTERVAL_SECONDS
    return hb * STALE_HEARTBEAT_MULTIPLIER


def tier_timeouts(tier: str,
                  base_silent: float = DEFAULT_SILENT_WINDOW_SECONDS,
                  base_task: float = DEFAULT_TASK_TIMEOUT_SECONDS) -> Tuple[float, float, float]:
    m = TIER_MULTIPLIERS.get(normalize_tier(tier) or "standard", 1.0)
    return float(base_silent) * m, float(base_task) * m, m


def resolve_policy(task: Optional[Dict[str, Any]] = None,
                   env: Optional[Dict[str, str]] = None,
                   cfg: Optional[Dict[str, Any]] = None,
                   base_task_timeout: Optional[float] = None) -> Dict[str, Any]:
    if cfg is None:
        try:
            from src.domains.runtime.engine.task_timeout import load_timeout_config
            cfg = load_timeout_config()
        except Exception:
            cfg = {}
    tenv = _task_env(task)
    proc_env = os.environ if env is None else env
    tier, tier_src = resolve_tier(task, cfg, env)

    silent = _positive_float(tenv.get(_ENV_SILENT_WINDOW))
    silent_src = "task-env"
    if silent is None:
        silent = _positive_float(proc_env.get(_ENV_SILENT_WINDOW))
        silent_src = "env"
    if silent is None:
        silent = DEFAULT_SILENT_WINDOW_SECONDS * TIER_MULTIPLIERS[tier]
        silent_src = f"tier:{tier}"

    extend_cap = _positive_float(tenv.get(_ENV_EXTEND_CAP))
    extend_cap_src = "task-env"
    if extend_cap is None:
        extend_cap = _positive_float(tenv.get(_ENV_EXTEND_LIMIT))
    if extend_cap is None:
        extend_cap = _positive_float(proc_env.get(_ENV_EXTEND_CAP))
        extend_cap_src = "env"
        if extend_cap is None:
            extend_cap = _positive_float(proc_env.get(_ENV_EXTEND_LIMIT))
    if extend_cap is None:
        extend_cap = DEFAULT_SILENT_WINDOW_SECONDS * TIER_MULTIPLIERS[tier]
        extend_cap_src = f"tier:{tier}"

    task_timeout = _positive_float(tenv.get(_ENV_TASK_TIMEOUT))
    tt_src = "task-env"
    if task_timeout is None:
        skill = str((task or {}).get("skill") or "").strip()
        repo = str((task or {}).get("repo_key") or "").strip()
        agent = str((task or {}).get("agent_type") or "").strip().lower()
        for section, key in (("per_skill", skill), ("per_repo", repo),
                             ("agent_defaults", agent)):
            if not key:
                continue
            v = _section_timeout(cfg, section, key)
            if v is not None:
                task_timeout = v
                tt_src = f"{section}:{key}"
                break
    if task_timeout is None and base_task_timeout is not None:
        task_timeout = _positive_float(base_task_timeout)
        tt_src = "resolved"
    if task_timeout is None:
        task_timeout = _positive_float(proc_env.get(_ENV_TASK_TIMEOUT))
        tt_src = "env"
    if task_timeout is None:
        task_timeout = DEFAULT_TASK_TIMEOUT_SECONDS * TIER_MULTIPLIERS[tier]
        tt_src = f"tier:{tier}"

    hb_req = tenv.get(_ENV_HEARTBEAT_INTERVAL) or proc_env.get(_ENV_HEARTBEAT_INTERVAL)
    heartbeat = derive_heartbeat_interval(silent, hb_req)

    stale = _positive_float(tenv.get(_ENV_STALE_WINDOW))
    stale_src = "task-env"
    if stale is None:
        stale = _positive_float(proc_env.get(_ENV_STALE_WINDOW))
        stale_src = "env"
    if stale is None:
        stale = derive_stale_window(heartbeat)
        stale_src = "derived"

    total_budget = None
    total_budget_src = ""
    for _key in (_ENV_TOTAL_BUDGET_TASK, _ENV_TOTAL_BUDGET):
        total_budget = _positive_float(tenv.get(_key))
        if total_budget is not None:
            total_budget_src = "task-env"
            break
    if total_budget is None:
        for _key in (_ENV_TOTAL_BUDGET_TASK, _ENV_TOTAL_BUDGET):
            total_budget = _positive_float(proc_env.get(_key))
            if total_budget is not None:
                total_budget_src = "env"
                break
    if total_budget is None:
        total_budget = _positive_float(cfg.get("total_budget"))
        if total_budget is not None:
            total_budget_src = "config"
    if total_budget is None:
        total_budget_cap = DEFAULT_TASK_TIMEOUT_SECONDS * DEFAULT_TOTAL_BUDGET_CAP_MULTIPLIER
        total_budget = min(
            max(float(task_timeout) * DEFAULT_TOTAL_BUDGET_MULTIPLIER,
                max(float(task_timeout), tier_max_task_timeout())),
            total_budget_cap)
        total_budget_src = "derived"
    if total_budget < float(task_timeout):
        total_budget = float(task_timeout)
        total_budget_src = "clamped"

    poll = _positive_float(tenv.get(_ENV_PROGRESS_POLL))
    if poll is None:
        poll = _positive_float(proc_env.get(_ENV_PROGRESS_POLL))
    if poll is None:
        poll = min(DEFAULT_PROGRESS_POLL_INTERVAL_SECONDS,
                   max(0.01, float(silent) / 10.0),
                   max(0.01, float(task_timeout) / 10.0))

    return {
        "tier": tier,
        "tier_source": tier_src,
        "silent_window": float(silent),
        "silent_window_source": silent_src,
        "extend_cap": float(extend_cap),
        "extend_cap_source": extend_cap_src,
        "task_timeout": float(task_timeout),
        "task_timeout_source": tt_src,
        "renewal_cap": max(float(task_timeout), tier_max_task_timeout()),
        "heartbeat_interval": float(heartbeat),
        "stale_window": float(stale),
        "stale_window_source": stale_src,
        "total_budget": float(total_budget),
        "total_budget_source": total_budget_src,
        "progress_poll_interval": float(poll),
    }


def resolve_policy_for_injection(task: Optional[Dict[str, Any]] = None,
                                 task_env: Optional[Dict[str, str]] = None,
                                 cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    merged: Dict[str, str] = {str(k): str(v) for k, v in os.environ.items()}
    if isinstance(task_env, dict):
        merged.update({str(k): str(v) for k, v in task_env.items() if v is not None})
    return resolve_policy(task=task, env=merged, cfg=cfg)


def apply_policy_env(env: Dict[str, str],
                     task: Optional[Dict[str, Any]] = None,
                     cfg: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    try:
        p = resolve_policy_for_injection(task=task, task_env=env, cfg=cfg)
        silent = int(round(p["silent_window"]))
        env.setdefault("RUNTIME_TIMEOUT_TIER", str(p["tier"]))
        env.setdefault("AGENT_SILENT_WINDOW", str(silent))
        env.setdefault(_ENV_EXTEND_CAP, str(int(round(p["extend_cap"]))))
        env.setdefault("HERMES_SILENT_TIMEOUT", str(silent))
        env.setdefault("RUNTIME_TOOL_SILENT_TIMEOUT", str(silent))
        env.setdefault("RUNTIME_TASK_TIMEOUT", str(int(round(p["task_timeout"]))))
        env.setdefault(_ENV_TOTAL_BUDGET_TASK, str(int(round(p["total_budget"]))))
        env.setdefault("RUNTIME_HEARTBEAT_INTERVAL",
                       str(int(round(p["heartbeat_interval"]))))
        env.setdefault("RUNTIME_STALE_WINDOW", str(int(round(p["stale_window"]))))
        return p
    except Exception:
        return None


def heartbeat_enforce_after(env: Optional[Dict[str, str]] = None) -> bool:
    src = os.environ if env is None else env
    raw = str(src.get(HEARTBEAT_ENFORCE_AFTER_ENV, "")).strip().lower()
    return raw in ("1", "true", "yes", "on")


def progress_inflight_threshold(silent_window: float, extend_cap: float) -> float:
    win = _positive_float(silent_window) or DEFAULT_SILENT_WINDOW_SECONDS
    cap = _positive_float(extend_cap)
    base = float(win) * PROGRESS_INFLIGHT_FACTOR
    if cap is None:
        return base
    return max(base, float(win) + 2.0 * float(cap))


def silence_verdict(*, silent_elapsed: float, silent_window: float,
                    last_heartbeat_age: Optional[float] = None,
                    heartbeat_interval: Optional[float] = None,
                    process_alive: bool = False,
                    extension_exhausted: bool = False,
                    last_tool_call_age: Optional[float] = None,
                    last_reasoning_age: Optional[float] = None,
                    progress_threshold: Optional[float] = None) -> Dict[str, Any]:
    try:
        win = float(silent_window)
    except (TypeError, ValueError):
        win = DEFAULT_SILENT_WINDOW_SECONDS
    try:
        elapsed = float(silent_elapsed)
    except (TypeError, ValueError):
        elapsed = 0.0
    hb = _positive_float(heartbeat_interval) or DEFAULT_HEARTBEAT_INTERVAL_SECONDS
    hb_age = last_heartbeat_age
    heartbeat_active = hb_age is not None and float(hb_age) <= hb * 1.5
    stdout_active = elapsed <= win
    liveness_active = bool(process_alive or heartbeat_active)
    progress_active = False
    if last_tool_call_age is not None or last_reasoning_age is not None:
        thr = _positive_float(progress_threshold) or win
        _tool = (float(last_tool_call_age) if last_tool_call_age is not None
                 else float("inf"))
        _reason = (float(last_reasoning_age) if last_reasoning_age is not None
                   else float("inf"))
        progress_active = _tool <= thr or _reason <= thr
    if progress_active:
        liveness_active = True
    if extension_exhausted and not progress_active:
        liveness_active = False
    active = bool(stdout_active or liveness_active)
    reason = ""
    if not active:
        if extension_exhausted:
            reason = "silence_extend_cap_exhausted"
        elif hb_age is None:
            reason = "no_output_no_heartbeat"
        else:
            reason = "no_output_stale_heartbeat"
    return {
        "active": active,
        "terminate": not active,
        "reason": reason,
        "silent_elapsed": elapsed,
        "heartbeat_age": hb_age,
        "process_alive": bool(process_alive),
        "extension_exhausted": bool(extension_exhausted),
        "progress_active": bool(progress_active),
        "last_tool_call_age": last_tool_call_age,
        "last_reasoning_age": last_reasoning_age,
    }


def decide_timeout_action(*, elapsed: float, task_timeout: float,
                          total_budget: float, silent_elapsed: float,
                          silent_window: float, progress_active: bool) -> Dict[str, Any]:
    try:
        elapsed_v = float(elapsed)
    except (TypeError, ValueError):
        elapsed_v = 0.0
    try:
        budget_v = float(total_budget)
    except (TypeError, ValueError):
        budget_v = 0.0
    try:
        base_v = float(task_timeout)
    except (TypeError, ValueError):
        base_v = 0.0
    try:
        silent_v = float(silent_elapsed)
    except (TypeError, ValueError):
        silent_v = 0.0
    try:
        window_v = float(silent_window)
    except (TypeError, ValueError):
        window_v = DEFAULT_SILENT_WINDOW_SECONDS

    if budget_v > 0 and elapsed_v >= budget_v:
        return {"action": "timeout", "reason": "timeout_budget_exhausted",
                "progress_active": bool(progress_active),
                "elapsed": elapsed_v, "total_budget": budget_v}
    if progress_active:
        return {"action": "continue", "reason": "progress",
                "progress_active": True, "elapsed": elapsed_v}
    if silent_v >= window_v:
        return {"action": "timeout", "reason": "silent_timeout",
                "progress_active": False, "silent_elapsed": silent_v,
                "silent_window": window_v}
    if base_v > 0 and elapsed_v >= base_v:
        return {"action": "timeout", "reason": "no_progress_after_budget",
                "progress_active": False, "elapsed": elapsed_v}
    return {"action": "continue", "reason": "grace",
            "progress_active": False, "elapsed": elapsed_v}


def timeout_task_type(task: Optional[Dict[str, Any]]) -> str:
    if not isinstance(task, dict):
        return "unknown"
    return str(task.get("agent_type") or task.get("skill") or "unknown")


def timeout_attribution(task: Optional[Dict[str, Any]] = None,
                        base_task_timeout: Optional[float] = None,
                        cfg: Optional[Dict[str, Any]] = None,
                        env: Optional[Dict[str, str]] = None,
                        timeout_snapshot: Optional[Dict[str, Any]] = None) -> str:
    try:
        p = resolve_policy(task=task, env=env, cfg=cfg,
                           base_task_timeout=base_task_timeout)
        _explicit = []
        _scope = os.environ if env is None else env
        _tenv = _task_env(task)
        for _key, _actual, _src in (
                (_ENV_TASK_TIMEOUT, p["task_timeout"], p["task_timeout_source"]),
                (_ENV_SILENT_WINDOW, p["silent_window"], p["silent_window_source"])):
            _tagged = _src in (_SRC_TASK_ENV, _SRC_ENV)
            if not _tagged and _src == _SRC_RESOLVED:
                _raw = _tenv.get(_key)
                if _positive_float(_raw) is None and isinstance(_scope, Mapping):
                    _raw = _scope.get(_key)
                _val = _positive_float(_raw)
                _tagged = (_val is not None
                           and abs(float(_actual) - _val) < _OVERRIDE_EPS)
            if _tagged:
                _explicit.append(_key)
        _override = (", overridden_by_env=" + ",".join(_explicit)
                     if _explicit else "")
        _renewal = ""
        if isinstance(timeout_snapshot, dict):
            if timeout_snapshot.get("renewal_count") is not None:
                _renewal += f", renewal_count={timeout_snapshot.get('renewal_count')}"
            _lep = timeout_snapshot.get("last_effective_progress_at")
            if _lep:
                _renewal += f", last_effective_progress_at={_lep}"
        return (f", tier={p['tier']}, "
                f"silent_window={int(round(p['silent_window']))}s{_override}, "
                f"task_type={timeout_task_type(task)}{_renewal}")
    except Exception:
        return f", task_type={timeout_task_type(task)}"


def build_timeout_failure_message(task: Optional[Dict[str, Any]],
                                  task_timeout: float,
                                  attempts: int = 1,
                                  retries: int = 0,
                                  snapshot_text: str = "",
                                  cfg: Optional[Dict[str, Any]] = None,
                                  env: Optional[Dict[str, str]] = None,
                                  phase: str = "timeout",
                                  timeout_reason: str = "",
                                  timeout_snapshot: Optional[Dict[str, Any]] = None) -> str:
    msg = f"task timed out after {task_timeout}s"
    if attempts > 1:
        msg += f" (attempts: {attempts}, retries: {retries})"
    msg += (f" (timeout attribution{timeout_attribution(task, base_task_timeout=task_timeout, cfg=cfg, env=env, timeout_snapshot=timeout_snapshot)})")
    _elapsed = (timeout_snapshot or {}).get("elapsed_sec")
    if _elapsed is not None:
        msg += f", elapsed={_elapsed}s"
    if phase:
        msg += f", phase={phase}"
    if timeout_reason:
        msg += f", timeout_reason={timeout_reason}"
    if snapshot_text:
        msg += "\n" + snapshot_text
    return msg


_TODO_RE = re.compile(r"(?i)(?:^|\s)(?:- \[[ x]\]|TODO[: ]|FIXME[: ])")

_DIFF_CACHE: Dict[str, Tuple[float, str]] = {}
_DIFF_INFLIGHT: set = set()
_DIFF_LOCK = threading.Lock()
_DIFF_TTL_SECONDS = 60.0
_DIFF_CACHE_MAX = 256
_DIFF_PROBE_TIMEOUT_SECONDS = 5.0


def _prune_diff_cache_locked() -> None:
    try:
        cap = int(os.environ.get("GRAPE_DIFF_CACHE_MAX") or _DIFF_CACHE_MAX)
    except (TypeError, ValueError):
        cap = _DIFF_CACHE_MAX
    excess = len(_DIFF_CACHE) - cap
    if excess <= 0:
        return
    for key, _ent in sorted(_DIFF_CACHE.items(), key=lambda kv: kv[1][0])[:excess]:
        _DIFF_CACHE.pop(key, None)


def _refresh_git_diff(cwd: str) -> None:
    out = ""
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), "diff", "--stat"],
            capture_output=True, text=True,
            timeout=_positive_float(os.environ.get(
                "GRAPE_DIFF_PROBE_TIMEOUT_SECONDS")) or _DIFF_PROBE_TIMEOUT_SECONDS)
        out = (proc.stdout or "").strip()[-2000:]
    except Exception:
        out = ""
    finally:
        with _DIFF_LOCK:
            _DIFF_CACHE[cwd] = (time.monotonic(), out)
            _prune_diff_cache_locked()
            _DIFF_INFLIGHT.discard(cwd)


def git_diff_stat_cached(cwd: Optional[str], ttl: float = _DIFF_TTL_SECONDS) -> str:
    if not cwd:
        return ""
    key = str(cwd)
    now = time.monotonic()
    with _DIFF_LOCK:
        ent = _DIFF_CACHE.get(key)
        if ent and now - ent[0] < ttl:
            return ent[1]
        if key in _DIFF_INFLIGHT:
            return ent[1] if ent else ""
        _DIFF_INFLIGHT.add(key)
    threading.Thread(target=_refresh_git_diff, args=(key,), daemon=True).start()
    with _DIFF_LOCK:
        ent = _DIFF_CACHE.get(key)
    return ent[1] if ent else ""


def build_progress_snapshot(cwd: Optional[str], last_text: str = "",
                            step_count: int = 0, tool_count: int = 0,
                            attempt: int = 0,
                            max_text: int = 1200) -> Dict[str, Any]:
    try:
        _attempt = max(0, int(attempt or 0))
    except (TypeError, ValueError):
        _attempt = 0
    snap: Dict[str, Any] = {
        "worktree_diff_stat": "",
        "todo": [],
        "last_step": "",
        "step_count": int(step_count or 0),
        "tool_count": int(tool_count or 0),
        "attempt": _attempt,
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if cwd:
        try:
            snap["worktree_diff_stat"] = git_diff_stat_cached(cwd)
        except Exception:
            pass
    text = str(last_text or "")
    if text:
        lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
        snap["last_step"] = "\n".join(lines[-5:])[-max_text:]
        snap["todo"] = [ln for ln in lines if _TODO_RE.search(ln)][-20:]
    return snap


def render_progress_snapshot_text(snap: Optional[Dict[str, Any]]) -> str:
    if not isinstance(snap, dict) or not any(
            snap.get(k) for k in ("worktree_diff_stat", "todo", "last_step")):
        return ""
    parts = ["[progress_snapshot]"]
    if snap.get("phase"):
        parts.append(f"phase={snap['phase']}")
    if snap.get("worktree_diff_stat"):
        parts.append("worktree_diff_stat:\n" + str(snap["worktree_diff_stat"]))
    if snap.get("todo"):
        parts.append("todo:\n" + "\n".join(str(x) for x in snap["todo"]))
    if snap.get("last_step"):
        parts.append("last_step:\n" + str(snap["last_step"]))
    parts.append(f"step_count={snap.get('step_count', 0)} "
                 f"tool_count={snap.get('tool_count', 0)}")
    return "\n".join(parts)