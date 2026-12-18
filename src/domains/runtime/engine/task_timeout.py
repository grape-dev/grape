from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, Optional, Tuple

from src.domains.runtime.engine.no_progress_policy import tier_no_progress_threshold

#: 全局兜底超时（秒）——与旧硬编码 3600 保持一致，未配置路径行为不回退
DEFAULT_TASK_TIMEOUT = 3600.0

#: agent 级默认超时：coding 长任务上调至 7200（Issue #516 验收：≥7200s）。
#: 其余 agent 不在映射中 → 走全局默认 3600（不回退）。
AGENT_TIMEOUT_DEFAULTS: Dict[str, float] = {
    "coding": 7200.0,
}

#: 超时自动重试次数上限（M2）：防雪崩，验收要求 ≥1 次
DEFAULT_TIMEOUT_RETRIES = 1

#: 重试前退避间隔（秒）
DEFAULT_RETRY_BACKOFF_SEC = 30.0

#: Issue #2793：单任务无进展自动重派次数上限（与 timeout_retries 对齐，防雪崩）。
#: Issue #3741 起 0 的语义是「不重派、命中即收口 failed(reason=no_progress)」——
#: 上限耗尽不再「留给原失败路径」（原路径要等 3600s 超时，期间空转任务继续占用引擎）。
DEFAULT_NO_PROGRESS_RETRIES = 1

DEFAULT_NO_PROGRESS_ENABLED = True

#: Issue #6745：终态诊断随 errors 落库时使用的失败阶段标签——补偿路径据此把
#: 无进展挂起与超时同进程退出区分开，无需再从文案反推。
NO_PROGRESS_FAILURE_PHASE = "stalled"
TIMEOUT_FAILURE_PHASE = "timeout"

#: Issue #3741：连续相同 tool+input 指纹的步数阈值（0 = 关闭指纹判据）。
#: 实测死循环表现为同一条 `sleep 115; tail ...; pgrep ...` 重复 43 次（约 115s/次），
#: 8 步（约 15 分钟内）足以识别空转，又不至于把「正常重试同一命令两三次」误判。
DEFAULT_NO_PROGRESS_REPEAT_STEPS = 8

#: Issue #3741：指纹判据的「每步耗时预算」（秒），用于从步数阈值推导参与窗口。
#: 实测空转节奏是同一条 `sleep 115; tail ...; pgrep ...` 每 ~115s 一步（43 次），
#: 120s 留 5s 余量；窗口必须覆盖 repeat_steps × 该预算，否则高阈值永远无法命中。
REPEAT_STEP_BUDGET_SECONDS = 120.0

#: Issue #3741：指纹判据的参与窗口（秒；0 = 自动推导
#: max(no_progress_timeout_sec, repeat_steps × REPEAT_STEP_BUDGET_SECONDS)）。
#: 为什么不能直接复用 no_progress_timeout_sec：默认阈值 ÷ 115s/步只有约 5 步落在窗口内，
#: 8 步阈值在窗口内永远不可能连续命中 → 主场景（死循环空转）不被识别。
DEFAULT_NO_PROGRESS_REPEAT_WINDOW_SEC = 0

#: Issue #2793：无进展阈值/重派次数的任务级显式 env（手动调参，最高优先）。
_NO_PROGRESS_TIMEOUT_ENV = "RUNTIME_NO_PROGRESS_TIMEOUT"
_NO_PROGRESS_RETRIES_ENV = "RUNTIME_NO_PROGRESS_RETRIES"
_NO_PROGRESS_ENABLED_ENV = "RUNTIME_NO_PROGRESS_ENABLED"
_NO_PROGRESS_REPEAT_STEPS_ENV = "RUNTIME_NO_PROGRESS_REPEAT_STEPS"
_NO_PROGRESS_REPEAT_WINDOW_ENV = "RUNTIME_NO_PROGRESS_REPEAT_WINDOW"

#: 超时 fail 消息签名（PR #722 审查建议集中定义）：worker 侧超时 kill 上报
#: `task timed out after {N}s`，alerts.py / metric_rollup.py 的 M3 观测按此
#: LIKE 过滤聚合——签名常量集中在此，避免双处硬编码后消息改版导致指标静默失效。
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

    # 1. 任务级显式 env（手动调参，最高优先）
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

    # 4. agent 默认（coding=7200，其余不回退）
    v = _lookup(cfg, "agent_defaults", agent) or _positive_number(AGENT_TIMEOUT_DEFAULTS.get(agent))
    if v is not None:
        return v, f"agent-default:{agent}"

    v = _positive_number(env.get("RUNTIME_TASK_TIMEOUT"))
    if v is not None:
        return v, "env:RUNTIME_TASK_TIMEOUT"

    # 6. 兜底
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


# ── Issue #2793：无进展（假死）自愈配置链 ────────────────────────────────
#
# 优先级（高 → 低）：
#   1. 任务级 env_extra（RUNTIME_NO_PROGRESS_TIMEOUT / _RETRIES / _ENABLED /
#      _REPEAT_STEPS / _REPEAT_WINDOW）
#   2. per_skill[skill] 的 dict 条目字段（no_progress_timeout_sec 等）
#   3. per_repo[repo_key] 的 dict 条目字段
#   4. agent_defaults[agent_type] 的 dict 条目字段（Issue #6049 起仅 no_progress_timeout_sec 走此层，
#      其余 no_progress_* 字段不读该层）
#   5. 配置文件顶层 no_progress_timeout_sec / no_progress_retries / no_progress_enabled /
#      no_progress_repeat_steps / no_progress_repeat_window_sec
#   6. 进程 env 同名变量
#   7. 默认值（分档基础阈值 / 1 次 / 开启，见 no_progress_policy）
# 非法值（0/负/NaN/非数字/坏 JSON）一律静默回退下一层，坏配置不得拖垮主链路。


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
    # Issue #6049：阈值支持按 agent_type（coding/qa/sre）覆盖，长任务可放宽。
    # 复用既有 agent_defaults 配置段（与任务超时同一配置源，不新增平行入口）。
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
    # Issue #6792：显式配置全未命中时按任务类型分档（推理型取
    # no_progress_policy.DEFAULT_NO_PROGRESS_TIMEOUT_SEC / 长耗时 2400s）；
    # 未归类任务回落同一基础值，来源 token 为 "default"。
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
