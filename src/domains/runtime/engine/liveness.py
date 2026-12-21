import os
import time

from src.kernel.config import log
from src.domains.runtime.engine.no_progress_policy import (
    DEFAULT_NO_PROGRESS_TIMEOUT_SEC as _BASE_NO_PROGRESS_TIMEOUT_SEC,
    REASONING_ALIASES,
)

_DEFAULT_PENDING_STREAM_ACTIVE_WINDOW_SECONDS = 600


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(float(str(raw).strip()))
    except Exception:
        log.warning(f"{name}={raw!r} 不是合法整数，回落默认 {default}")
        return default
    if value <= 0:
        log.warning(f"{name}={value} 非正数，回落默认 {default}")
        return default
    return value


PENDING_STREAM_ACTIVE_WINDOW_SECONDS = _env_int(
    "PENDING_STREAM_ACTIVE_WINDOW_SECONDS", _DEFAULT_PENDING_STREAM_ACTIVE_WINDOW_SECONDS)

# 兼容既有引用（模块内旧名 / 用例断言）——值同源，不再各自定义。
_PENDING_STREAM_ACTIVE_WINDOW_SECONDS = PENDING_STREAM_ACTIVE_WINDOW_SECONDS


# ===================== Issue #4902：心跳 + 无进展双判据 =====================
# 背景：只看心跳（或只看静默时长）都会漏判——进程仍心跳但业务步骤原地打转、
# 任一判据超窗即 ``stalled``，事件不得再以 completed/exit_code=0 静默收口。
# Issue #5222 收敛：本段只保留「心跳」判据与两个窗口来源；「无进展」判据不再在这里
# 组合关系与优先级见模块 docstring 与 ``stall_verdict`` 的说明。
# B2 数值来源（架构守护整改 2026-11-28）：600s 是策略上界而非实测值——须同时
# 大于心跳周期与最慢合法静默窗口（健康探针默认 60s 级），并小于任务级超时预算。
# <undecided: 需要 stalled 事件时长的生产分布（p95/p99）来替换为实测档位；
# 待决策清单见本 PR Pending decisions，复核人签署前保持策略上界>

_DEFAULT_HEARTBEAT_STALL_SECONDS = 600
# 与心跳窗**不再同值**：进展窗跟任务侧基础阈值同口径（见下），心跳窗独立判定
# 运行时心跳新鲜度；两窗各自成判据，不再沿用「同值对称」的说法。
# 这是「进展窗」的默认值——任务侧可被 per-skill/per-repo/任务 env 的
# `no_progress_timeout_sec` 覆盖，但仍只有这一个判据入口（classify_progress）。
# 与任务侧基础阈值同口径（cleanup 用它判定 pending 自报事件是否还值得等）：两侧
# 必须同值，否则事件先于任务被回收，回复落空（#1071/#5165 误判形态）。故本值派生自
# no_progress_policy.DEFAULT_NO_PROGRESS_TIMEOUT_SEC，不另立数字。
_DEFAULT_PROGRESS_STALL_SECONDS = int(_BASE_NO_PROGRESS_TIMEOUT_SEC)


def default_progress_stall_seconds() -> int:
    """进展窗默认值（公开入口）：跨模块引用走这里，不读私有常量。"""
    return _DEFAULT_PROGRESS_STALL_SECONDS


def heartbeat_stall_window_seconds() -> int:
    return _env_int("LIVENESS_HEARTBEAT_STALL_SECONDS",
                    _DEFAULT_HEARTBEAT_STALL_SECONDS)


def progress_stall_window_seconds() -> int:
    return _env_int("LIVENESS_PROGRESS_STALL_SECONDS",
                    _DEFAULT_PROGRESS_STALL_SECONDS)


def stall_verdict(*, now_epoch, last_heartbeat_epoch=None, last_progress_epoch=None,
                  heartbeat_window=None, progress_window=None,
                  permission_blocked=False, terminal=False,
                  last_activity_epoch=None, last_reasoning_epoch=None,
                  since_epoch=None, exemption_max_seconds=None,
                  tool_open_since=None) -> dict:
    from src.domains.runtime.engine.finish_reason import (
        FINISH_STALLED, FINISH_BLOCKED_PERMISSION,
    )
    hb_win = float(heartbeat_window if heartbeat_window is not None
                   else heartbeat_stall_window_seconds())
    pg_win = float(progress_window if progress_window is not None
                   else progress_stall_window_seconds())
    out = {"stalled": False, "finish_reason": "", "terminal": bool(terminal),
           "stall_reason": "", "heartbeat_age": None, "progress_age": None,
           "progress_verdict": "", "stall_kind": ""}
    if terminal:
        return out

    now = float(now_epoch)
    hb_age = None if last_heartbeat_epoch is None else max(0.0, now - float(last_heartbeat_epoch))
    pg_age = None if last_progress_epoch is None else max(0.0, now - float(last_progress_epoch))
    out["heartbeat_age"] = hb_age
    out["progress_age"] = pg_age

    if hb_age is None and pg_age is None:
        out["stall_reason"] = "unknown"
        return out

    # 无进展判据：唯一实现在 classify_progress（时间戳/窗口同一份，不另写比较）。
    prog = classify_progress(
        now_epoch=now, since_epoch=since_epoch, threshold=pg_win,
        last_activity_at=last_activity_epoch,
        last_reasoning_at=last_reasoning_epoch,
        last_effective_progress_at=last_progress_epoch,
        exemption_max_seconds=exemption_max_seconds,
        tool_open_since=tool_open_since)
    out["progress_verdict"] = prog["progress_verdict"]
    if prog["progress_verdict"] == PROGRESS_VERDICT_STALLED:
        out["stall_kind"] = prog["stall_kind"]

    reasons = []
    if hb_age is not None and hb_age >= hb_win:
        reasons.append("heartbeat_missing")
    if prog["progress_verdict"] == PROGRESS_VERDICT_STALLED:
        reasons.append("no_progress")
    if not reasons:
        return out

    out["stalled"] = True
    out["stall_reason"] = "+".join(reasons)
    out["finish_reason"] = (FINISH_BLOCKED_PERMISSION if permission_blocked
                            else FINISH_STALLED)
    return out



# Issue #6792：reasoning 信号的引擎无关单一来源是 no_progress_policy.REASONING_ALIASES。
# opencode 上报 reasoning、atomcode 适配层把 reasoning.delta 归一为 reasoning、ACP 引擎
# 上报 thinking/thought；任务侧 / 事件侧 / worker 探针统一按 REASONING_EVENT_TYPES 归一。
REASONING_EVENT_TYPES = REASONING_ALIASES

#: 工具调用/工具回执：工具心跳，计入有效进展（跑命令、写文件、commit 都落在这里）。
TOOL_USE_EVENT_TYPES = frozenset({"tool_use"})
TOOL_RESULT_EVENT_TYPES = frozenset({"tool_result", "tool_finish"})
TOOL_CALL_EVENT_TYPES = TOOL_USE_EVENT_TYPES | TOOL_RESULT_EVENT_TYPES

MESSAGE_EVENT_TYPES = frozenset({"text"})

#: 有效进展 = 工具心跳 + 消息产出。**不含** reasoning / step_start / step_finish：
#: step_start|step_finish 是「引擎转了一圈」的心跳，reasoning-only 的空转步骤同样会发，
#: 计入就等于把 reasoning 空转重新洗成「有进展」，判据失效。
EFFECTIVE_PROGRESS_EVENT_TYPES = TOOL_CALL_EVENT_TYPES | MESSAGE_EVENT_TYPES

#: 所有已知执行流事件（「最后活动时间」口径）。未知类型**不算**活动：`ProgressProbe.feed`
#: 只把 `events` 计数 +1 就返回，不更新 `last_activity_at`（防上游新增噪声事件把空转洗成
#: 「有活动」）；已知但不在下面三类的落到 `activity`，照常更新活动时间。
#: `heartbeat` 归 activity 而非 unknown（#5222 架构守护复审 Medium）：事件侧 sweeper 的
#: `_pending_self_report_live_seqs` 只按本函数豁免（`classify_event != unknown` 才进
#: `stamps`），worker 周期心跳（task_activity.py `last_heartbeat_epoch` 同一数据源）若被归
#: unknown，heartbeat-only 任务的事件会被判 stalled 回收、任务侧却因心跳存活不回炉——
#: 两侧口径分叉（#1071/#5165 要防的误判）。心跳只证明「执行流活着」，不算有效进展：
#: `EFFECTIVE_PROGRESS_EVENT_TYPES` 不含 heartbeat（与 task_activity.py 的进展判据
#: 「显式排除心跳」同口径）。
KNOWN_EVENT_TYPES = EFFECTIVE_PROGRESS_EVENT_TYPES | REASONING_EVENT_TYPES | frozenset({
    "step_start", "step_finish", "usage", "session", "raw", "error", "task:retry",
    "api_call", "api_response", "done", "other", "heartbeat",
})

PROGRESS_VERDICT_PROGRESS = "progress"
PROGRESS_VERDICT_REASONING_IDLE = "reasoning_idle"
PROGRESS_VERDICT_TOOL_RUNNING = "tool_running"
PROGRESS_VERDICT_STALLED = "stalled"

STALL_STREAM_SILENT = "stream_silent"
STALL_REASONING_EXHAUSTED = "reasoning_idle_exhausted"
STALL_ENGINE_IDLE = "engine_heartbeat_without_progress"
STALL_NO_DATA = "no_progress_data"

DIAGNOSTIC_FIELD_NAMES = (
    "progress_verdict",
    "stall_kind",
    "last_activity_sec",
    "last_tool_call_sec",
    "last_reasoning_sec",
    "last_effective_progress_sec",
    "progress_window_sec",
    "reasoning_exemption_max_sec",
    "reasoning_active",
    "last_tool_open_sec",
    "tool_in_flight_max_sec",
)

#: reasoning 豁免上限相对窗口的倍数（默认 3×阈值 = 1980s @660s 阈值）。
#: B2 数值登记（见 docs/issue-5222/plan.md §2.2.1）：3× 是从 seq=151404 轨迹（健康
#: reasoning 段实测 215s）推导的策略上界（8 倍余量），并 < 2× 重派叠加窗；confidence
#: provisional——待 reasoning-only 任务 p95 实测后由 env
#: NO_PROGRESS_REASONING_EXEMPTION_MAX_SECONDS 或本值收紧，勿再凭空改。
_REASONING_EXEMPTION_MAX_FACTOR = 3

#: 「工具在飞」豁免上限相对窗口的倍数（默认 4×阈值 = 2640s @660s）。
#: 与 stall_observe.LONG_RUNNING_THRESHOLD_FACTOR 同一倍数（同族「长耗时工具」判据，
#: 不另立第三个数）：长命令/长终端输出的墙钟时长在几分钟量级，阈值一倍以上是常态。
TOOL_IN_FLIGHT_MAX_FACTOR = 4


def reasoning_exemption_max(threshold_seconds: float) -> float:
    try:
        base = float(threshold_seconds)
    except (TypeError, ValueError):
        base = float(progress_stall_window_seconds())
    if base <= 0:
        base = float(progress_stall_window_seconds())
    _env_cap = _env_int("NO_PROGRESS_REASONING_EXEMPTION_MAX_SECONDS",
                        int(base * _REASONING_EXEMPTION_MAX_FACTOR))
    return float(max(_env_cap, base))


def tool_in_flight_max(threshold_seconds: float) -> float:
    """某任务生效的「工具在飞」上限（秒）。

    工具从 `tool_use` 到回执的间隔就是一次命令的墙钟时长：云沙箱/长命令分支里
    npm install / pytest / terraform apply 都在几分钟量级，超过判死阈值一倍以上是常态，
    所以默认按 `阈值 × 4` 给。

    env `NO_PROGRESS_TOOL_IN_FLIGHT_MAX_SECONDS` 覆盖该值，但结果不低于阈值本身——
    低于阈值等于在飞豁免消失，工具一开始执行就会被判死。有了上限，卡死的工具也不会
    永久豁免：超过上限仍需回到判死/重派路径。
    """
    try:
        base = float(threshold_seconds)
    except (TypeError, ValueError):
        base = float(progress_stall_window_seconds())
    if base <= 0:
        base = float(progress_stall_window_seconds())
    _env_cap = _env_int("NO_PROGRESS_TOOL_IN_FLIGHT_MAX_SECONDS",
                        int(base * TOOL_IN_FLIGHT_MAX_FACTOR))
    return float(max(_env_cap, base))


# ===================== Issue #7159：心跳存活零进展的执法到期 =====================
# classify_progress 回答「有没有进展」；本段回答「心跳豁免什么时候到期」。两者分开是
# 因为心跳只证明执行流活着（见 KNOWN_EVENT_TYPES 注释）：心跳存活、有效进展冻结的任务
# 会一直判 stalled，却没有任何一方回收，可以永久 running。
# 到期只由**时间下限**给出，不按巡查次数累加：次数衡量的是扫描周期，不是任务的静默
# 时长——用次数提前执法会在阈值后一两轮就回炉，把仍在合法静默里的长构建、长工具误杀。
# 1800s 是策略上界：短于它就无法覆盖分钟级长命令（cloud sandbox/opencode 分支的工具在飞
# 期间没有任何新进展）；该值 provenance 为 provisional，等长命令墙钟分布实测后再收紧。
_DEFAULT_ENFORCE_MAX_SECONDS = 1800


def enforcement_max_seconds(threshold) -> float:
    """心跳存活时「零有效进展」的执法时间下限（自最后一次有效进展起算）。

    ``threshold`` 是任务生效的进展阈值（配置值，不是被心跳 stale 窗收紧后的判据窗口）。
    env `NO_PROGRESS_ENFORCE_MAX_SECONDS` 覆盖默认值，但结果不低于阈值本身——下限
    低于阈值等于阈值一到就执法，与 blanket 判死无差别。
    """
    try:
        base = float(threshold)
    except (TypeError, ValueError):
        base = float(progress_stall_window_seconds())
    if base <= 0:
        base = float(progress_stall_window_seconds())
    _env_cap = _env_int("NO_PROGRESS_ENFORCE_MAX_SECONDS",
                        int(max(base, float(_DEFAULT_ENFORCE_MAX_SECONDS))))
    return float(max(_env_cap, base))


ENFORCE_TRIGGER_MAX_SECONDS = "enforce_max_seconds"


def enforcement_due(*, now_epoch, since_epoch=None, threshold=None,
                    last_activity_at=None, last_tool_call_at=None,
                    last_reasoning_at=None, last_effective_progress_at=None,
                    tool_open_since=None, exemption_max_seconds=None,
                    enforce_floor_seconds=None) -> dict:
    """「心跳存活但零有效进展」的执法到期判据（任务侧与事件侧唯一入口）。

    两个 sweeper 原先用「心跳仍新鲜」直接豁免执法，于是心跳存活、有效进展冻结的任务
    可以永久 running。本函数不另立阈值，只回答「豁免到期没有」：

    - 进展判据仍由 ``classify_progress`` 单点给出。未判 ``stalled`` 一律不到期：
      ``tool_running``（工具在飞、引擎在等命令）与 ``reasoning_idle``（豁免窗内的真长
      推理）都落在这一支，长命令与长推理因此不误杀。
    - 判 ``stalled`` 后，只有距最后一次有效进展达到 ``enforcement_max_seconds`` 才到期；
      连续巡查次数不参与判定（见上段注释）。
    - ``threshold`` 是判据窗口，心跳 stale 窗会把它收紧到心跳周期量级；
      ``enforce_floor_seconds`` 是任务实际生效的进展阈值（未被 stale 窗收紧的那个），
      执法下限以它为基数——下限低于阈值，阈值一到就执法，与 blanket 判死无差别。
      缺省退回 ``threshold``（事件侧两侧同值，无需区分）。

    返回值里的 ``due`` / ``trigger`` / ``enforce_max_sec`` 是执法门输入，其余字段就是
    ``classify_progress`` 的结论，调用方不必再调一次判据。
    """
    prog = classify_progress(
        now_epoch=now_epoch, since_epoch=since_epoch, threshold=threshold,
        last_activity_at=last_activity_at,
        last_tool_call_at=last_tool_call_at,
        last_reasoning_at=last_reasoning_at,
        last_effective_progress_at=last_effective_progress_at,
        tool_open_since=tool_open_since,
        exemption_max_seconds=exemption_max_seconds)
    _floor = (prog["progress_window_sec"] if enforce_floor_seconds is None
              else enforce_floor_seconds)
    _ceiling = enforcement_max_seconds(_floor)
    out = dict(prog)
    out.update({"due": False, "trigger": "", "enforce_max_sec": _ceiling})
    if prog["progress_verdict"] != PROGRESS_VERDICT_STALLED:
        return out
    _eff = prog["last_effective_progress_sec"]
    if _eff is not None and float(_eff) >= _ceiling:
        out["due"] = True
        out["trigger"] = ENFORCE_TRIGGER_MAX_SECONDS
    return out


def classify_event(evt_type: str) -> str:
    _t = str(evt_type or "").strip().lower()
    if _t in TOOL_CALL_EVENT_TYPES:
        return "tool_call"
    if _t in MESSAGE_EVENT_TYPES:
        return "progress"
    if _t in REASONING_EVENT_TYPES:
        return "reasoning"
    if _t in KNOWN_EVENT_TYPES:
        return "activity"
    return "unknown"


def stream_active(age_seconds, window_seconds=None) -> bool:
    if age_seconds is None:
        return False
    _w = float(window_seconds) if window_seconds is not None else float(
        PENDING_STREAM_ACTIVE_WINDOW_SECONDS)
    try:
        return float(age_seconds) < _w
    except (TypeError, ValueError):
        return False


def _age(now_epoch: float, ts) -> float | None:
    if ts is None:
        return None
    try:
        return max(float(now_epoch) - float(ts), 0.0)
    except (TypeError, ValueError):
        return None


def classify_progress(*, now_epoch=None, since_epoch=None, threshold=None,
                      last_activity_at=None, last_tool_call_at=None,
                      last_reasoning_at=None, last_effective_progress_at=None,
                      exemption_max_seconds=None, tool_open_since=None) -> dict:
    _now = float(now_epoch) if now_epoch is not None else time.time()
    _thr = float(threshold) if threshold is not None else float(
        progress_stall_window_seconds())
    if _thr <= 0:
        _thr = float(progress_stall_window_seconds())
    _cap = float(exemption_max_seconds) if exemption_max_seconds is not None else \
        reasoning_exemption_max(_thr)
    _tool_cap = tool_in_flight_max(_thr)

    activity_age = _age(_now, last_activity_at)
    tool_age = _age(_now, last_tool_call_at)
    reasoning_age = _age(_now, last_reasoning_at)
    progress_age = _age(_now, last_effective_progress_at)
    open_age = _age(_now, tool_open_since)

    if progress_age is None:
        effective_age = _age(_now, since_epoch)
    else:
        effective_age = progress_age

    reasoning_active = stream_active(reasoning_age, _thr)

    if effective_age is None:
        verdict, kind = PROGRESS_VERDICT_STALLED, STALL_NO_DATA
    elif effective_age < _thr:
        verdict, kind = PROGRESS_VERDICT_PROGRESS, ""
    elif open_age is not None and open_age < _tool_cap:
        verdict, kind = PROGRESS_VERDICT_TOOL_RUNNING, "tool_in_flight"
    elif reasoning_active and effective_age < _cap:
        verdict, kind = PROGRESS_VERDICT_REASONING_IDLE, "reasoning_exempted"
    elif reasoning_active:
        verdict, kind = PROGRESS_VERDICT_STALLED, STALL_REASONING_EXHAUSTED
    elif not stream_active(activity_age, _thr):
        verdict, kind = PROGRESS_VERDICT_STALLED, STALL_STREAM_SILENT
    else:
        verdict, kind = PROGRESS_VERDICT_STALLED, STALL_ENGINE_IDLE

    return {
        "progress_verdict": verdict,
        "stall_kind": kind,
        "last_activity_sec": None if activity_age is None else round(activity_age),
        "last_tool_call_sec": None if tool_age is None else round(tool_age),
        "last_reasoning_sec": None if reasoning_age is None else round(reasoning_age),
        "last_effective_progress_sec": None if effective_age is None else round(effective_age),
        "progress_window_sec": _thr,
        "reasoning_exemption_max_sec": round(_cap),
        "reasoning_active": bool(reasoning_active),
        "last_tool_open_sec": None if open_age is None else round(open_age),
        "tool_in_flight_max_sec": round(_tool_cap),
    }


def diagnostic_fields(result: dict) -> dict:
    _r = result or {}
    return {k: _r.get(k) for k in DIAGNOSTIC_FIELD_NAMES if k in _r}


class ProgressProbe:

    def __init__(self, label: str = "", window_seconds=None):
        self.label = str(label or "")
        self.window_seconds = float(
            window_seconds if window_seconds is not None else progress_stall_window_seconds())
        self.started_at = time.time()
        self.last_activity_at = None
        self.last_tool_call_at = None
        self.last_reasoning_at = None
        self.last_effective_progress_at = None
        self.tool_calls = 0
        self.events = 0
        self._last_reported_verdict = ""
        self._last_warn_at = 0.0

    def feed(self, evt_type: str, now=None) -> None:
        try:
            _now = float(now) if now is not None else time.time()
            _kind = classify_event(evt_type)
            self.events += 1
            if _kind == "unknown":
                return
            self.last_activity_at = _now
            if _kind == "tool_call":
                self.tool_calls += 1
                self.last_tool_call_at = _now
                self.last_effective_progress_at = _now
            elif _kind == "progress":
                self.last_effective_progress_at = _now
            elif _kind == "reasoning":
                self.last_reasoning_at = _now
        except Exception:  # noqa: BLE001 - 诊断旁路绝不影响执行流
            return

    def snapshot(self, now=None) -> dict:
        _now = float(now) if now is not None else time.time()
        return classify_progress(
            now_epoch=_now, since_epoch=self.started_at, threshold=self.window_seconds,
            last_activity_at=self.last_activity_at,
            last_tool_call_at=self.last_tool_call_at,
            last_reasoning_at=self.last_reasoning_at,
            last_effective_progress_at=self.last_effective_progress_at,
        ) | {"tool_calls": self.tool_calls, "events": self.events}

    def check(self, now=None) -> dict | None:
        try:
            _now = float(now) if now is not None else time.time()
            _snap = self.snapshot(_now)
            _verdict = _snap.get("progress_verdict") or ""
            if _verdict == PROGRESS_VERDICT_PROGRESS:
                self._last_reported_verdict = _verdict
                return None
            if _verdict == self._last_reported_verdict and _now - self._last_warn_at < self.window_seconds:
                return None
            self._last_reported_verdict = _verdict
            self._last_warn_at = _now
            log.warning(
                f"[progress]{self.label} verdict={_verdict} kind={_snap.get('stall_kind')} "
                f"no_effective_progress={_snap.get('last_effective_progress_sec')}s "
                f"last_tool_call={_snap.get('last_tool_call_sec')}s "
                f"last_reasoning={_snap.get('last_reasoning_sec')}s "
                f"window={_snap.get('progress_window_sec')}s "
                f"exemption_max={_snap.get('reasoning_exemption_max_sec')}s "
                f"tool_calls={self.tool_calls} events={self.events}")
            return _snap
        except Exception:  # noqa: BLE001 - 诊断旁路绝不影响执行流
            return None
