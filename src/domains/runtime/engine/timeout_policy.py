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

#: 全局基准静默窗口（秒）——Issue #5165 Spec 基准值。
DEFAULT_SILENT_WINDOW_SECONDS = 600.0
#: 全局基准任务超时（秒）——Issue #5165 Spec 基准值。
DEFAULT_TASK_TIMEOUT_SECONDS = 1800.0
#: 结构化心跳默认周期（秒）。
DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 30.0
#: 心跳周期下限 / 上限（秒）。
MIN_HEARTBEAT_INTERVAL_SECONDS = 10.0
MAX_HEARTBEAT_INTERVAL_SECONDS = 120.0
#: 无进展 stale 阈值 = N × 心跳周期（默认 3× = 90s）。
STALE_HEARTBEAT_MULTIPLIER = 3.0
#: 在途工具/推理的单次静默豁免倍数（相对 silent_window）。
#: 与 liveness 的 reasoning 豁免（3× 进度阈值）同族：给单个长工具/长推理留出
#: 完成窗口，又保证豁免本身有界、可判死。
PROGRESS_INFLIGHT_FACTOR = 3.0

#: 分档倍率表（静默窗口 / 任务超时同倍率）。
TIER_MULTIPLIERS: Dict[str, float] = {
    "standard": 1.0,
    "long": 2.0,
    "xlong": 3.0,
    "max": 4.0,
}

#: skill 名 → 档位映射（命中即最高优先，覆盖场景/仓库配置与 agent_type 兜底）。
#: 优先级全貌见 ``resolve_tier`` docstring；任务级显式 env 仍在其上。
#: 数值口径见 docs/issue-516/spec.md：coding=7200（max），其余 agent=3600（long）。
#: 与 AGENT_TIER_DEFAULTS 共用同一份表，新增/调整只改这里，避免 skill 命中与
#: agent_type 兜底两套口径分叉（历史和故障形态就是两处各改一半）。
_NAME_TIER_DEFAULTS: Dict[str, str] = {
    "coding": "max",
    "coding-cli": "max",
    "coding-cli-1": "max",
    "qa": "long",
    "qa-cli": "long",
    # 文档口径“其余 agent=3600”：sre 由 standard 提升到 long。
    "sre": "long",
    # vod/issue 保留既有 1200s 静默窗口（长工作流 2.5h/30+ 轮，见
    # agent._AGENT_SILENT_TIMEOUTS），映射到 long 避免档位接入后反而缩短窗口。
    "issue": "long",
    "issue-cli": "long",
    "vod": "long",
    "vod-cli": "long",
}

#: Issue #5471：外层看门狗总预算倍率——基础 task_timeout 之外允许进度感知续跑的总时长上限。
#: 默认 2×：持续有进度的任务可在基础预算之外再跑同样长的时间，避免长 QA 被 1800s 截断；
#: 同时保留硬上限，防止长任务无限占用槽位。
DEFAULT_TOTAL_BUDGET_MULTIPLIER = 2.0
#: Issue #5471：总预算相对全局基准 task_timeout 的硬顶倍率（Spec §四「max 档硬顶 4× 基准」）。
#: 派生总预算不得超过 ``DEFAULT_TASK_TIMEOUT_SECONDS × 4 = 7200s``——否则 max 档
#: 2×7200=14400s 会突破档位上限。显式 env/配置属运维手动覆盖，不受此派生硬顶约束。
DEFAULT_TOTAL_BUDGET_CAP_MULTIPLIER = 4.0
#: Issue #5471：进度轮询间隔上限（秒）——分段等待期间检查 progress_snapshot/心跳的粒度。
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
)
TIMEOUT_SNAPSHOT_NUMERIC_KEYS = (
    "renewal_count", "renewal_cap", "renewed_task_timeout",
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

# ── Issue #6705：终态根因枚举 ──────────────────────────────────────────────
#: 收口诊断与事件 failure_info 共用一份口径，供事件视图区分「超时」「心跳存活但无
#: 有效进展」「引擎死亡」「worker 死亡」。与 #6696 的 termination_source 衔接：
#: 本单先覆盖调度侧可判定的两类，另外两类由显式证据写入，读侧按值原样透传。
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
    """把诊断/归因里的 root_cause 收敛到枚举值；未知值返回空串（不污染读侧）。"""
    v = str(value or "").strip().lower()
    return v if v in ROOT_CAUSES else ""


def root_cause_for_no_progress(*, heartbeat_alive: bool,
                               runtime_heartbeat_age: Optional[float] = None,
                               heartbeat_window: Optional[float] = None) -> str:
    """无进展收口的根因：心跳存活证明执行流仍在，否则按运行时心跳证据拆 death 两类。

    只有拿到 runtime 心跳且已过期才断言 worker_death（#5432：无证据不断言）；
    心跳证据不可用时按执行流停止归 engine_death。
    """
    if heartbeat_alive:
        return ROOT_CAUSE_NO_PROGRESS_HEARTBEAT_ALIVE
    if runtime_heartbeat_age is None:
        return ROOT_CAUSE_ENGINE_DEATH
    _win = _positive_float(heartbeat_window) or DEFAULT_SILENT_WINDOW_SECONDS
    if float(runtime_heartbeat_age) >= float(_win):
        return ROOT_CAUSE_WORKER_DEATH
    return ROOT_CAUSE_ENGINE_DEATH

#: 单一来源的两个视图：skill 名命中 / 自定义 skill 未命中时的 agent_type 兜底。
#: 用只读视图暴露，防止外部 import 后就地改写导致两张语义同时漂移（QA I-2）。
SKILL_TIERS: Mapping[str, str] = MappingProxyType(_NAME_TIER_DEFAULTS)
AGENT_TIER_DEFAULTS: Mapping[str, str] = SKILL_TIERS

#: 档位解析结果里的来源标签（归因判定用，避免魔数字符串散落 — CS2-01）。
_SRC_TASK_ENV = "task-env"
_SRC_ENV = "env"
_SRC_RESOLVED = "resolved"
_OVERRIDE_EPS = 0.5

#: 任务级 env 键（显式手动调参，最高优先）。
_ENV_SILENT_WINDOW = "AGENT_SILENT_WINDOW"
_ENV_TASK_TIMEOUT = "RUNTIME_TASK_TIMEOUT"
_ENV_HEARTBEAT_INTERVAL = "RUNTIME_HEARTBEAT_INTERVAL"
_ENV_TIER = "RUNTIME_TIMEOUT_TIER"
_ENV_STALE_WINDOW = "RUNTIME_STALE_WINDOW"
#: 无输出静默续期额度上限（任务级 env 最高优先，旧短名兼容）。
#: 与 AGENT_SILENT_WINDOW 同源解析，避免任务级续期额度被进程级默认旁路。
_ENV_EXTEND_CAP = "AGENT_SILENT_EXTEND_CAP"
_ENV_EXTEND_LIMIT = "AGENT_SILENT_LIMIT"
#: Issue #5471：外层看门狗总预算 / 进度轮询间隔（任务级 env 最高优先）。
#: 总预算同时接受 Spec §四 的 ``RUNTIME_TASK_TOTAL_BUDGET``（规范名）与历史短名
#: ``RUNTIME_TOTAL_BUDGET``。任务级 env 中任一键命中即优先于进程级 env。
_ENV_TOTAL_BUDGET_TASK = "RUNTIME_TASK_TOTAL_BUDGET"
_ENV_TOTAL_BUDGET = "RUNTIME_TOTAL_BUDGET"
_ENV_PROGRESS_POLL = "RUNTIME_PROGRESS_POLL_INTERVAL"

#: 服务端开关：缺心跳字段是否即判无进展。默认关闭（旧 worker 兼容窗口期内不误杀）。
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

    # 只有任务级 env 在此最高优先；进程级 env 是部署默认值，必须排在
    # skill/场景/仓库/agent_type 之后（见下方兜底），否则部署一旦设了
    # RUNTIME_TIMEOUT_TIER，coding=7200 等映射会被整批旁路。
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

    # agent_type 兜底，避免静默落到 standard=1800（文档口径 coding=7200/其余 3600）。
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
    # 窗口很小时（多为测试缩放的窗口）允许低于下限，保证心跳比静默判定更密。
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

    # 静默窗口：任务 env > 进程 env > 基准 × 档位
    silent = _positive_float(tenv.get(_ENV_SILENT_WINDOW))
    silent_src = "task-env"
    if silent is None:
        silent = _positive_float(proc_env.get(_ENV_SILENT_WINDOW))
        silent_src = "env"
    if silent is None:
        silent = DEFAULT_SILENT_WINDOW_SECONDS * TIER_MULTIPLIERS[tier]
        silent_src = f"tier:{tier}"

    # 静默续期额度上限：与 silent_window 同源（任务 env > 进程 env > 档位派生）。
    # 档位派生取基准静默窗口 × 档位倍率，让续期额度随分档放大；执行器再按
    # max_exec_seconds 收口，避免派生值超过单次执行预算。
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

    # 任务超时（单一来源）：任务 env > per-skill/per-repo/agent_defaults 显式配置
    # > 调用方已解析结果 > 进程 env > 基准 × 档位。
    # 说明：代码内写死的 agent 默认（``AGENT_TIMEOUT_DEFAULTS``，如 coding=7200）
    # 不再作为独立链路，统一由档位派生，避免「档位报 long 但真实超时仍走 7200」
    # 的归因分叉；但配置文件里运维显式写的 ``agent_defaults`` 属显式覆盖，仍生效。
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

    # Issue #5471：外层看门狗「基础预算 + 进度感知续跑」额度。
    # - total_budget：绝对墙钟上限（含续跑），默认 2× 基础 task_timeout，且硬顶 4× 基准；
    # - progress_poll_interval：分段等待期间检查进度/心跳的轮询间隔。
    # 优先级：任务级 env（规范名/历史短名）> 进程 env（同两键）> 配置 total_budget > 派生。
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
        # Spec §四：max 档硬顶 4× 基准，派生总预算不得突破该上限。
        total_budget_cap = DEFAULT_TASK_TIMEOUT_SECONDS * DEFAULT_TOTAL_BUDGET_CAP_MULTIPLIER
        total_budget = min(
            max(float(task_timeout) * DEFAULT_TOTAL_BUDGET_MULTIPLIER,
                max(float(task_timeout), tier_max_task_timeout())),
            total_budget_cap)
        total_budget_src = "derived"
    # 总预算不得低于基础预算（显式配置过小时回退到基础值，避免配置把长任务瞬间判死）。
    if total_budget < float(task_timeout):
        total_budget = float(task_timeout)
        total_budget_src = "clamped"

    poll = _positive_float(tenv.get(_ENV_PROGRESS_POLL))
    if poll is None:
        poll = _positive_float(proc_env.get(_ENV_PROGRESS_POLL))
    if poll is None:
        # 至少覆盖两个心跳周期，且不超过 30s；极小窗口（测试缩放）按窗口/10 收缩。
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
        # Issue #6705：外层预算同步注入——worker 环内检查与服务端超时巡检同源，
        # 避免环内先于/晚于外部执法产生口径分叉。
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
    """单个在途工具/推理允许无 stdout 的时长阈值。

    判死分支只在跨过一个 ``silent_window`` 后才复核，且进程存活续期把实际判死点
    推到约 2×silent_window；阈值若不显著大于该点，在 cap 耗尽处 tool/reasoning
    age 恒超阈值，双阈值判据结构性不可达（#6791 复审）。取
    ``max(3×window, window + 2×cap)``：随 extend_cap 放大，且至少 3 个窗口，
    保证默认档与任务级 cap（含 cap < window）下都可达。
    """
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
    # 1.5 数值来源（同族阈值配对）：无进展 stale 判据 = 3× 心跳周期
    # （derive_stale_window，timeout_policy.py:195）。活跃判据取 1.5×hb =
    # 「3×hb 判死线」的一半：单次心跳丢失 + 调度抖动（心跳下限 10s，本档默认
    # 30s，抖动 ≤15s）仍算活跃；连续丢 2 拍（≥3×hb）即落入 stale 分档，
    # 两个阈值成对递进，不会出现「既不活跃也不 stale」的悬空区间。
    heartbeat_active = hb_age is not None and float(hb_age) <= hb * 1.5
    stdout_active = elapsed <= win
    liveness_active = bool(process_alive or heartbeat_active)
    # 工具调用 / 推理事件是「进程存活但无 stdout」之外的真实推进信号：
    # 二者只要有一个在阈值内，就证明执行流仍在工作，续期额度耗尽也不得判死。
    # 缺失（旧引擎不上报该事件）时回落 process_alive + heartbeat 判据，不引入新误杀。
    # 阈值由调用方按 ``progress_inflight_threshold`` 给出：它必须大于进程存活续期
    # 的实际判死点，否则判死分支进入时 age 恒超阈值，progress_active 恒 False。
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
        # 进程/心跳只能有界续期：额度耗尽后不再算活跃（防无限续命）。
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
        # 显式部署/任务 env（RUNTIME_TASK_TIMEOUT / AGENT_SILENT_WINDOW）优先且
        # 不乘档位：此时档位只影响未显式项。归因必须标出这个前提，否则会出现
        # 「tier=max + timed out after 3600」这种自相矛盾的串（QA M-1）。
        _explicit = []
        _scope = os.environ if env is None else env
        _tenv = _task_env(task)
        for _key, _actual, _src in (
                (_ENV_TASK_TIMEOUT, p["task_timeout"], p["task_timeout_source"]),
                (_ENV_SILENT_WINDOW, p["silent_window"], p["silent_window_source"])):
            # 优先信权威来源字段；只有 "resolved"（调用方把实际值当 base 传进来）
            # 才用值相等反推——否则「配置段恰好等于 env 值」会误标（QA 第6轮）：
            # task env 优先于进程 env（os.environ 需按 Mapping 读，不是 dict）。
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
    if phase:
        msg += f", phase={phase}"
    if timeout_reason:
        msg += f", timeout_reason={timeout_reason}"
    if snapshot_text:
        msg += "\n" + snapshot_text
    return msg


_TODO_RE = re.compile(r"(?i)(?:^|\s)(?:- \[[ x]\]|TODO[: ]|FIXME[: ])")

#: git diff --stat 结果缓存（cwd → (monotonic_ts, text)）。
#: 快照采集位于事件循环线程内，同步 subprocess 每 60s 阻塞最多 5s 不可接受；
#: 这里改为「缓存 + 后台线程刷新」：调用方永远立即拿到上次结果，刷新不阻塞主链路。
_DIFF_CACHE: Dict[str, Tuple[float, str]] = {}
_DIFF_INFLIGHT: set = set()
_DIFF_LOCK = threading.Lock()
# 60.0 数值来源（新鲜度 ≥ 采集频率）：diff 快照服务于无进展判定与续跑展示，
# 其有效粒度 = 心跳上报节奏（默认 30s，timeout_policy.py:32）。TTL 取 2× 心跳
# 周期 = 60s：快照滞后不超过 2 拍，同时把 subprocess 成本摊薄到 ≤1 次/分钟。
_DIFF_TTL_SECONDS = 60.0
#: cwd → 缓存条目上限（Issue #5165 QA 四轮 S4）：长生命周期进程多 worktree 下
#: 按 cwd 只增不减会无界增长，按刷新时间淘汰最旧条目。
#: 256 为默认估计值：<undecided: 需要单条 diff-stat 体积分布与并发 worktree 数
#: 的实测后校准>；可经 GRAPE_DIFF_CACHE_MAX 覆盖（与下方每条 ≤2000 字符截断
#: 合读，256×2KB ≈ 512KB 常驻内存上界）。
_DIFF_CACHE_MAX = 256
#: diff 探针 subprocess 预算默认 5s：<undecided: 需要大仓/高负载下
#: `git diff --stat` 耗时分布的实测基准>；可经 GRAPE_DIFF_PROBE_TIMEOUT_SECONDS
#: 覆盖。5s = 相对本地毫秒级耗时的一个数量级余量，且远小于 _DIFF_TTL_SECONDS=60s
#: 刷新粒度，即使打满也不影响快照新鲜度。
_DIFF_PROBE_TIMEOUT_SECONDS = 5.0


def _prune_diff_cache_locked() -> None:
    # GRAPE_DIFF_CACHE_MAX 可覆盖默认 256（取值依据见常量注释，<undecided> 待实测校准）。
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
            # 探针预算走常量 + env（GRAPE_DIFF_PROBE_TIMEOUT_SECONDS），
            # 默认 5s 的取值依据见上方 _DIFF_PROBE_TIMEOUT_SECONDS 注释。
            capture_output=True, text=True,
            timeout=_positive_float(os.environ.get(
                "GRAPE_DIFF_PROBE_TIMEOUT_SECONDS")) or _DIFF_PROBE_TIMEOUT_SECONDS)
        # 2000 数值来源（载荷上界）：`diff --stat` 的行数 = 触碰文件数 + 汇总行，
        # 2000 字符足够容纳 ~60 个文件的 stat 明细；超出部分保留尾部（汇总行），
        # 与 _DIFF_CACHE_MAX=256 的 512KB 内存上界折算同源。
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
                            # 1200 数值来源（载荷上界）：last_step 只服务续跑展示与
                            # 无进展诊断，1200 字符 ≈ 30 行 × 40 列的终端可视窗口；
                            # 与 diff-stat 的 2000 字符同族（timeout_policy.py
                            # _refresh_git_diff），共同上限 ≪ 事件载荷预算
                            # （event_store.py A2A context cap 500/400 同源思路）。
                            max_text: int = 1200) -> Dict[str, Any]:
    """构建可续跑工作快照：worktree diff stat + todo 摘要 + 最后完成步骤。

    全部 best-effort：git 不存在/非仓库/超时 → diff 字段留空，不影响主链路。
    ``attempt`` 落进快照标明计数的执行代次：续跑读取据此区分「本轮已完成」与
    「上一轮留下的计数」，回队后的新 attempt 不被旧计数回填。
    """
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
        # -5 / -20 数值来源（展示预算）：last_step 只保留最近 5 行 = 续跑时最先
        # 对齐的上下文；todo 清单保留最近 20 条 = 一次屏幕的可扫读量，更早条目
        # 已由 step_count/tool_count 聚合数字承载。两者均受 max_text 总长兜底。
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