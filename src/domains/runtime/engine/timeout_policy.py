"""Issue #5165：超时 / 心跳策略单一来源（timeout policy）。

背景：此前的长任务判活分散在两处且口径漂移——
- worker 侧 ``executor._silent_window`` 只按 stdout 静默计时，长命令/长思考无输出即被 -1/-9 误杀；
- 服务端 ``scheduler._sweep_no_progress_tasks`` 只按 ``task_messages`` 活跃度回炉，
  没有「进程存活 + 结构化心跳」双轨，心跳在但无 stdout 的任务仍会被回炉。

本模块收敛超时家族的数值来源，供 worker（executor）与服务端（scheduler）**同源**读取：
- 静默窗口 ``silent_window``（基准 600s）；
- 任务超时 ``task_timeout``（基准 1800s）；
- 心跳周期 ``heartbeat_interval``（默认 30s，下限 10s / 上限 120s，且 ≤ silent_window/10）；
- 无进展 stale 阈值 ``stale_window``（默认 3× 心跳周期 = 90s）。

分档（standard 1× / long 2× / xlong 3× / max 4×）由 skill / agent_type 兜底 / 场景 / 全局优先级解析；
默认口径见 docs/issue-516/spec.md：coding=7200（max）、其余 agent=3600（long），
自定义 skill 名未命中映射表时按 agent_type 兜底，不再静默落到 standard=1800。
所有数值都允许任务级 env 显式覆盖（手动调参最高优先，且不再重复乘档位）。
配置文件复用 ``task_timeout.load_timeout_config``（坏配置静默回落默认）。
"""
from __future__ import annotations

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

#: 单一来源的两个视图：skill 名命中 / 自定义 skill 未命中时的 agent_type 兜底。
#: 用只读视图暴露，防止外部 import 后就地改写导致两张语义同时漂移（QA I-2）。
SKILL_TIERS: Mapping[str, str] = MappingProxyType(_NAME_TIER_DEFAULTS)
AGENT_TIER_DEFAULTS: Mapping[str, str] = SKILL_TIERS

#: 档位解析结果里的来源标签（归因判定用，避免魔数字符串散落 — CS2-01）。
_SRC_TASK_ENV = "task-env"
_SRC_ENV = "env"
_SRC_RESOLVED = "resolved"
#: 值相等判定的容差（秒）；归因只做展示，0.5s 足以吸收浮点/取整误差。
_OVERRIDE_EPS = 0.5

#: 任务级 env 键（显式手动调参，最高优先）。
_ENV_SILENT_WINDOW = "AGENT_SILENT_WINDOW"
_ENV_TASK_TIMEOUT = "RUNTIME_TASK_TIMEOUT"
_ENV_HEARTBEAT_INTERVAL = "RUNTIME_HEARTBEAT_INTERVAL"
_ENV_TIER = "RUNTIME_TIMEOUT_TIER"
_ENV_STALE_WINDOW = "RUNTIME_STALE_WINDOW"
#: Issue #5471：外层看门狗总预算 / 进度轮询间隔（任务级 env 最高优先）。
#: 总预算同时接受 Spec §四 的 ``RUNTIME_TASK_TOTAL_BUDGET``（规范名）与历史短名
#: ``RUNTIME_TOTAL_BUDGET``。任务级 env 中任一键命中即优先于进程级 env。
_ENV_TOTAL_BUDGET_TASK = "RUNTIME_TASK_TOTAL_BUDGET"
_ENV_TOTAL_BUDGET = "RUNTIME_TOTAL_BUDGET"
_ENV_PROGRESS_POLL = "RUNTIME_PROGRESS_POLL_INTERVAL"

#: 服务端开关：缺心跳字段是否即判无进展。默认关闭（旧 worker 兼容窗口期内不误杀）。
HEARTBEAT_ENFORCE_AFTER_ENV = "HEARTBEAT_ENFORCE_AFTER"


def _positive_float(raw: Any) -> Optional[float]:
    """正有限数值才有效（0/负/NaN/非数字 → None）。"""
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
    """解析任务 env（env_extra 解密失败/坏 JSON → 空 dict）。"""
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
    """配置段里的显式超时值（标量或 ``{"timeout": N}`` 形态）。"""
    raw = _lookup_section(cfg, section, key)
    if isinstance(raw, dict):
        raw = raw.get("timeout")
    return _positive_float(raw)


def normalize_tier(name: Any) -> str:
    """档位名归一；未知返回空串。"""
    t = str(name or "").strip().lower()
    return t if t in TIER_MULTIPLIERS else ""


def match_skill_tier(skill: Any) -> str:
    """skill → SKILL_TIERS 键（精确优先，其次按 ``key-`` 前缀最长匹配）。

    Issue #5471：旧实现只做精确匹配，``qa-mattpocock`` / ``coding-cli-2`` 这类
    带后缀的场景 skill 会漏配落到 standard（1800s），长 QA 因此被外层超时截断。
    这里做前缀归一：``qa-mattpocock`` → ``qa``，``coding-cli-2`` → ``coding-cli``。
    匹配必须落在 ``-`` 边界上，避免 ``coder`` 误命中 ``coding``。
    """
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
    """解析任务档位，返回 ``(tier, source)``。

    优先级（高 → 低）：任务级显式 env > skill 映射 > skill 配置 > 场景配置 >
    仓库配置 > agent_type 兜底 > 全局 env > standard。
    """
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

    # skill 名未命中（自定义 skill 如 atomic-pr-qa / deploy-cli）时按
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
    """从静默窗口派生心跳周期（下限 10s / 上限 120s，且 ≤ silent_window/10）。"""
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
    """无进展 stale 阈值 = 3× 心跳周期（默认 90s）。"""
    hb = _positive_float(heartbeat_interval) or DEFAULT_HEARTBEAT_INTERVAL_SECONDS
    return hb * STALE_HEARTBEAT_MULTIPLIER


def tier_timeouts(tier: str,
                  base_silent: float = DEFAULT_SILENT_WINDOW_SECONDS,
                  base_task: float = DEFAULT_TASK_TIMEOUT_SECONDS) -> Tuple[float, float, float]:
    """档位 → (silent_window, task_timeout, multiplier)。未知档位按 standard。"""
    m = TIER_MULTIPLIERS.get(normalize_tier(tier) or "standard", 1.0)
    return float(base_silent) * m, float(base_task) * m, m


def resolve_policy(task: Optional[Dict[str, Any]] = None,
                   env: Optional[Dict[str, str]] = None,
                   cfg: Optional[Dict[str, Any]] = None,
                   base_task_timeout: Optional[float] = None) -> Dict[str, Any]:
    """解析单任务超时/心跳策略（worker 与 scheduler 同源）。

    显式 env（任务级 / 进程级）优先且**不再乘档位**；未显式配置时按档位放大基准值。
    ``base_task_timeout`` 用于承接既有 ``task_timeout.resolve_task_timeout`` 的解析结果
    （per-skill/per-repo/agent 默认已含具体值，不再二次放大）。
    """
    # Issue #5165（QA 四轮 S2）：cfg 未显式传入时必须先加载配置文件，
    # 否则 per_skill / per_repo / agent 默认只在 resolve_tier 内部局部加载、
    # 不回流到本函数的 per_skill/per_repo 分支——运行时配置的更长超时会被静默
    # 丢弃（实测 coding-cli-1=10800 被解析成 3600）。worker 的 agent.py /
    # cloud_worker.py / 看门狗 / executor 调用点均不传 cfg，此加载是必需路径。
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
        total_budget = min(float(task_timeout) * DEFAULT_TOTAL_BUDGET_MULTIPLIER,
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
        "task_timeout": float(task_timeout),
        "task_timeout_source": tt_src,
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
    """注入路径专用：任务 env 叠加在进程 ``os.environ`` 之上解析策略。

    ``agent.py`` / ``cloud_worker.py`` 的注入点此前把「任务 env dict」直接当进程 env
    传给 ``resolve_policy``，导致部署级 ``os.environ`` 的 ``RUNTIME_TASK_TIMEOUT`` /
    ``AGENT_SILENT_WINDOW`` 等在该路径被忽略；而看门狗 ``resolve_policy(task=t)``
    （env=None）仍读 ``os.environ``，同一任务出现两套超时值。这里以 ``os.environ``
    为底、任务 env 覆盖（任务级手动调参仍最高优先），保证注入点与看门狗同源。
    """
    merged: Dict[str, str] = {str(k): str(v) for k, v in os.environ.items()}
    if isinstance(task_env, dict):
        merged.update({str(k): str(v) for k, v in task_env.items() if v is not None})
    return resolve_policy(task=task, env=merged, cfg=cfg)


def apply_policy_env(env: Dict[str, str],
                     task: Optional[Dict[str, Any]] = None,
                     cfg: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """解析并注入超时/心跳策略 env（``agent.py`` / ``cloud_worker.py`` 共用）。

    以 ``os.environ`` 为底叠加任务 env 解析（与看门狗同源），再以 ``setdefault``
    写入，保留 ``env_extra`` 显式手动调参优先。返回解析出的 policy；异常时返回
    ``None``，由调用方走旧链路兜底。
    """
    try:
        p = resolve_policy_for_injection(task=task, task_env=env, cfg=cfg)
        silent = int(round(p["silent_window"]))
        env.setdefault("RUNTIME_TIMEOUT_TIER", str(p["tier"]))
        env.setdefault("AGENT_SILENT_WINDOW", str(silent))
        env.setdefault("HERMES_SILENT_TIMEOUT", str(silent))
        env.setdefault("RUNTIME_TOOL_SILENT_TIMEOUT", str(silent))
        env.setdefault("RUNTIME_TASK_TIMEOUT", str(int(round(p["task_timeout"]))))
        env.setdefault("RUNTIME_HEARTBEAT_INTERVAL",
                       str(int(round(p["heartbeat_interval"]))))
        env.setdefault("RUNTIME_STALE_WINDOW", str(int(round(p["stale_window"]))))
        return p
    except Exception:
        return None


def heartbeat_enforce_after(env: Optional[Dict[str, str]] = None) -> bool:
    """旧 worker 兼容开关：缺心跳字段是否即判无进展（默认关闭）。"""
    src = os.environ if env is None else env
    raw = str(src.get(HEARTBEAT_ENFORCE_AFTER_ENV, "")).strip().lower()
    return raw in ("1", "true", "yes", "on")


def silence_verdict(*, silent_elapsed: float, silent_window: float,
                    last_heartbeat_age: Optional[float] = None,
                    heartbeat_interval: Optional[float] = None,
                    process_alive: bool = False,
                    extension_exhausted: bool = False) -> Dict[str, Any]:
    """双轨静默判定（纯函数）：stdout / 心跳 / 进程存活任一活跃即可续期。

    口径（Issue #5165 复审）：
    - ``stdout_active`` = 静默未超窗（**真实进展**，由 stdout 触发的 _last_output 驱动）；
    - ``heartbeat_active`` = 心跳新鲜（**进程存活**信号，不等同真实进展）；
    - ``process_alive`` = 探活存活（**进程存活**信号）。
    - 心跳/探活只提供**有界续期**：``extension_exhausted=True`` 时视为不活跃，
      避免「心跳周期重置静默计时」绕过 ``_silent_extend_cap`` 硬上限，
      让活着但卡死的任务必须等 task_timeout。

    用于 executor 判活 seam 与单测；executor 以本函数为终止判据的单一来源。
    """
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
    if extension_exhausted:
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
    }


def decide_timeout_action(*, elapsed: float, task_timeout: float,
                          total_budget: float, silent_elapsed: float,
                          silent_window: float, progress_active: bool) -> Dict[str, Any]:
    """Issue #5471：外层看门狗到期决策（纯函数）。

    输入：任务已运行时长、基础预算、总预算、距上次进度/心跳的静默时长、静默窗口、
    当前是否有持续进度（progress_snapshot/心跳新鲜）。

    规则（与 #3634/#5165 口径一致）：
    1. 先看总预算：``elapsed >= total_budget`` → 必然判超时（硬上限，防无限占用槽位）；
    2. 有持续进度 → 继续等待（不 kill），即便已超过基础 task_timeout；
    3. 无进度且静默已达 ``silent_window`` → 静默超时（真静默 600s 即判死）；
    4. 无进度但尚未静默满窗 → 短续期继续观察；
    5. 已过基础预算且无新进度 → 预算耗尽超时（不再无限等静默）。

    说明：内置档位的 silent_window 均小于 task_timeout，规则 3 先命中，故规则 5
    的 ``no_progress_after_budget`` 仅在显式把 ``AGENT_SILENT_WINDOW`` 调到大于
    ``task_timeout``（或配置更长静默窗）时可达——属显式手动调参下的合法分支。
    """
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
    """超时归因里的任务类型：agent_type 优先，其次 skill，最后 unknown。"""
    if not isinstance(task, dict):
        return "unknown"
    return str(task.get("agent_type") or task.get("skill") or "unknown")


def timeout_attribution(task: Optional[Dict[str, Any]] = None,
                        base_task_timeout: Optional[float] = None,
                        cfg: Optional[Dict[str, Any]] = None,
                        env: Optional[Dict[str, str]] = None) -> str:
    """超时归因串（``tier`` / ``silent_window`` / ``task_type`` 三项同源）。

    归因值由 ``resolve_policy`` 单一来源解析，避免 fail 文案与 executor 实际窗口分叉。
    解析失败时仍输出 task_type，保证失败文案至少可归因到任务类型。
    """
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
        return (f", tier={p['tier']}, "
                f"silent_window={int(round(p['silent_window']))}s{_override}, "
                f"task_type={timeout_task_type(task)}")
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
                                  timeout_reason: str = "") -> str:
    """构造分档超时 fail 文案（含归因与可选 progress_snapshot）。

    保留 ``task timed out after {N}s`` 签名（Issue #516 / #4448 的 classify_phase
    依赖），在签名后追加归因；自动重试时保留 attempts/retries。
    Issue #5471：终态显式带 ``phase`` 与触发原因（``silent_timeout`` /
    ``timeout_budget_exhausted`` / ``no_progress_after_budget``），便于归因。
    """
    msg = f"task timed out after {task_timeout}s"
    if attempts > 1:
        msg += f" (attempts: {attempts}, retries: {retries})"
    msg += f" (timeout attribution{timeout_attribution(task, base_task_timeout=task_timeout, cfg=cfg, env=env)})"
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
    """非阻塞获取 ``git diff --stat``：返回缓存（可能为空），后台线程限频刷新。"""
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
                            # 1200 数值来源（载荷上界）：last_step 只服务续跑展示与
                            # 无进展诊断，1200 字符 ≈ 30 行 × 40 列的终端可视窗口；
                            # 与 diff-stat 的 2000 字符同族（timeout_policy.py
                            # _refresh_git_diff），共同上限 ≪ 事件载荷预算
                            # （event_store.py A2A context cap 500/400 同源思路）。
                            max_text: int = 1200) -> Dict[str, Any]:
    """构建可续跑工作快照：worktree diff stat + todo 摘要 + 最后完成步骤。

    全部 best-effort：git 不存在/非仓库/超时 → diff 字段留空，不影响主链路。
    """
    snap: Dict[str, Any] = {
        "worktree_diff_stat": "",
        "todo": [],
        "last_step": "",
        "step_count": int(step_count or 0),
        "tool_count": int(tool_count or 0),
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
    """快照 → 便于落到 result 的可读文本块（空快照返回空串）。"""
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