"""pending_self_report 活跃窗 + 无进展判据：任务侧与事件侧共用的唯一一份定义。

背景（Issue #1071）：主控重启时 `terminate_active_agents` 把仍在执行的 REMOTE 任务置
`pending_self_report`，任务不再是 queued/dispatched/running。两层 sweeper 都要判「这条
任务是不是还在写执行流」：

- 任务侧 `scheduler._sweep_pending_self_report_timeouts`：活跃流豁免，命中则不判超时；
- 事件侧 `cleanup.sweep_stuck_events_once`：pending_self_report 任务活跃时事件不判 failed。

两处曾经各写一份 600（一处字面量、一处 env 可覆盖）——运维调 env 后两侧判据分叉，
正是「任务被判死、事件还 running」的复现路径。这里收敛为单一来源。

数值来源：600s 与 sweeper 扫描周期（60s）量级匹配，避免无限豁免；真沉默任务最多延迟
一轮被判死。见 docs/issue-1071/spec.md。

判据的全部来源（本模块是唯一一份，禁止任何调用方另写一套）
------------------------------------------------------------------
两个信号、一个入口，优先级固定（Issue #4902 + Issue #5222 收敛结果）：

1. **心跳判据**（`stall_verdict`，Issue #4902）：远端任务 `agent_runtimes.last_seen_at`
   距 now ≥ `heartbeat_stall_window_seconds()`（env `LIVENESS_HEARTBEAT_STALL_SECONDS`，
   默认 600s）→ `heartbeat_missing`。direct/降级任务不采信心跳（失联 runtime 的陈旧
   `last_seen_at` 会误杀健康长任务，见 `scheduler._heartbeat_trustworthy`）。
2. **有效进展判据**（`classify_progress`，Issue #5222）：工具调用 + 面向用户的消息产出
   距 now ≥ 生效进展窗 → `stalled`；只有 reasoning 在输出且在豁免上限内 → `reasoning_idle`
   （只诊断，不判死）。
3. **组合关系**：`stall_verdict` = 心跳判据 + 转调 `classify_progress` 的有效进展判据。
   二者**并列（OR）**：心跳缺失独立成立，进展判据不会被心跳信号「洗白」；
   反向也成立——`reasoning_idle` 只豁免进展判据、不豁免心跳判据（远端进程都不上报了，
   推理再热闹也不代表任务活着）。

阈值来源（单一）：

- 心跳窗：`heartbeat_stall_window_seconds()`；
- 进展窗：`progress_stall_window_seconds()`（env `LIVENESS_PROGRESS_STALL_SECONDS`，
  默认 600s）是**默认值**；任务侧优先用该任务生效的 `task_timeout.no_progress_timeout_sec`
  （skill/repo/任务 env 覆盖链，且被 `timeout_policy.stale_window` 只收紧不放宽），
  见 `scheduler._sweep_no_progress_tasks`；
- reasoning 豁免上限：`reasoning_exemption_max()`（阈值 ×3 起步，env
  `NO_PROGRESS_REASONING_EXEMPTION_MAX_SECONDS` 可抬高、不接受低于阈值）。

运维口径：docs/issue-5222/ops-threshold.md。

Issue #5222：把「有输出」拆成「有输出」与「有有效进展」两个维度
------------------------------------------------------------------
现象：event seq=151404（codearts 引擎 / runtime_id=17789）在持续输出 reasoning 后中断，
静默 831s 被判 `NO_PROGRESS_REQUEUE(reason=no_activity)`。只看「最后活动时间」无法区分
两种情况，而两者的处置完全不同：

| 形态 | 执行流 | 有效进展 | 该做什么 |
|------|--------|---------|---------|
| reasoning 空转 | 有（reasoning 持续） | 无（长时间无工具调用/无产出） | 先诊断，超过豁免上限才判死 |
| 真实卡死 / 引擎流中断 | 无 | 无 | 按阈值判死并重派（保持原语义） |

因此本模块新增两个时间戳口径（`last_tool_call_at` / `last_effective_progress_at`）与
三态判定函数 `classify_progress()`：

- **最后活动时间**（`last_activity_at`）：任何执行流事件（含 reasoning/step_start）写入
  `task_messages.created_at` 的最新时刻 —— **只作「reasoning 空转」诊断信号，不参与判死**；
- **最后工具调用时间**（`last_tool_call_at`）：`tool_use` / `tool_result` / `tool_finish`
  三类事件的时刻，回答「工具心跳还在不在」；
- **最后有效进展时间**（`last_effective_progress_at`）：工具调用 + 面向用户的消息产出
  （`text`）的时刻，**纯 reasoning 与 step_start/step_finish 不计入** —— 判死以此为准。

判死原因的区分（写入 `task_errors.stall_kind`，见 `diagnostic_fields()`）：

- `stream_silent`：连执行流都没有了（活动时间也超窗）→ 引擎流中断/子进程挂起/上报停滞；
- `reasoning_idle_exhausted`：reasoning 一直在输出，但有效进展超豁免上限 → reasoning 空转；
- `engine_heartbeat_without_progress`：有 step_start/step_finish 之类心跳，但无任何进展；
- `no_progress_data`：完全没有可解析的执行流（数据缺失，保守判死，沿用「宁可误回收」）。
"""
import os
import time

from src.kernel.config import log

_DEFAULT_PENDING_STREAM_ACTIVE_WINDOW_SECONDS = 600


def _env_int(name: str, default: int) -> int:
    """读整型 env；空值/非数字/非正数一律回落默认并告警，避免 import 期抛错打挂进程。"""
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
#
# 背景：只看心跳（或只看静默时长）都会漏判——进程仍心跳但业务步骤原地打转、
# 或执行流偶发一条消息但核心步骤无推进。终态语义要求把两类信号都算进 stall：
# 任一判据超窗即 ``stalled``，事件不得再以 completed/exit_code=0 静默收口。
#
# Issue #5222 收敛：本段只保留「心跳」判据与两个窗口来源；「无进展」判据不再在这里
# 另写一份，统一转调 ``classify_progress``（有效进展 + reasoning 有界豁免）。
# 组合关系与优先级见模块 docstring 与 ``stall_verdict`` 的说明。

# B2 数值来源（架构守护整改 2026-11-28）：600s 是策略上界而非实测值——须同时
# 大于心跳周期与最慢合法静默窗口（健康探针默认 60s 级），并小于任务级超时预算。
# <undecided: 需要 stalled 事件时长的生产分布（p95/p99）来替换为实测档位；
# 待决策清单见本 PR Pending decisions，复核人签署前保持策略上界>
_DEFAULT_HEARTBEAT_STALL_SECONDS = 600
# 同上：与心跳窗口同值以保持「任一信号超窗即 stalled」的对称判定（见上注释）。
# 这是「进展窗」的默认值——任务侧可被 per-skill/per-repo/任务 env 的
# `no_progress_timeout_sec` 覆盖，但仍只有这一个判据入口（classify_progress）。
_DEFAULT_PROGRESS_STALL_SECONDS = 600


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
                  since_epoch=None, exemption_max_seconds=None) -> dict:
    """心跳 + 有效进展双判据（纯函数，供 sweeper / 聚合读侧复用）。

    判据（并列 OR，组合关系是显式声明的，不是两套并行口径）：

    - 心跳缺失：now - last_heartbeat ≥ heartbeat_window（Issue #4902，仅远端任务有值）；
    - 无进展：**委托** ``classify_progress``（Issue #5222 的唯一进展判据）判定为
      ``stalled``——只有 reasoning 在输出、仍在豁免上限内时它是 ``reasoning_idle``，
      不计入 ``no_progress``（只诊断、不判死）。

    优先级：心跳缺失独立成立，不会因为进展判据说「有进展」而被豁免；``reasoning_idle``
    只豁免进展判据、不豁免心跳判据。``permission_blocked`` 优先归 ``blocked_permission``；
    已终态（terminal）不判 stalled（终态完成后不再需要活性判定）。

    时间戳缺失（None）按「无法证明活跃」处理：心跳与进展时间戳**同时**缺失时一律返回
    unknown（不猜测；此时即使给了起点 ``since_epoch`` 也不推断——起点只作进展判据的
    窗口下界，不单独构成「已判死」证据）。只要两者之一存在，就委托 ``classify_progress``
    出进展判据（``since_epoch`` 在其中作起点下界）。

    返回值除既有 ``stalled``/``finish_reason``/``stall_reason``/``heartbeat_age``/
    ``progress_age`` 外，追加透出 ``progress_verdict``/``stall_kind``（追加式，
    既有键名语义不变）。
    """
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
        exemption_max_seconds=exemption_max_seconds)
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


# ── Issue #5222：事件分类（worker 侧 stream 事件与 server 侧 task_messages.type 同一套字符串）──

#: 纯推理输出：只证明「模型还在想」，不产生任何副作用。
REASONING_EVENT_TYPES = frozenset({"reasoning"})

#: 工具调用/工具回执：工具心跳，计入有效进展（跑命令、写文件、commit 都落在这里）。
TOOL_CALL_EVENT_TYPES = frozenset({"tool_use", "tool_result", "tool_finish"})

#: 面向用户的消息产出：也计入有效进展（产出了可见结论，不是空转）。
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

# 判定结论（`progress_verdict`）
PROGRESS_VERDICT_PROGRESS = "progress"              # 窗口内有有效进展 → 不判死
PROGRESS_VERDICT_REASONING_IDLE = "reasoning_idle"  # 只有 reasoning 在动，仍在豁免上限内 → 只诊断
PROGRESS_VERDICT_STALLED = "stalled"                # 无有效进展且无豁免 → 走原判死/重派路径

# 判死细分原因（`stall_kind`）
STALL_STREAM_SILENT = "stream_silent"                          # 执行流也停了
STALL_REASONING_EXHAUSTED = "reasoning_idle_exhausted"          # reasoning 空转超豁免上限
STALL_ENGINE_IDLE = "engine_heartbeat_without_progress"         # 有心跳无进展
STALL_NO_DATA = "no_progress_data"                             # 无任何可解析执行流

#: 写入 task_errors 的诊断字段（`diagnostic_fields()` 的稳定键集，刻意追加式、不改既有键名）。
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
)

#: reasoning 豁免上限相对窗口的倍数（默认 3×阈值 = 1800s @600s 阈值）。
#: B2 数值登记（见 docs/issue-5222/plan.md §2.2.1）：3× 是从 seq=151404 轨迹（健康
#: reasoning 段实测 215s）推导的策略上界（8 倍余量），并 < 2× 重派叠加窗；confidence
#: provisional——待 reasoning-only 任务 p95 实测后由 env
#: NO_PROGRESS_REASONING_EXEMPTION_MAX_SECONDS 或本值收紧，勿再凭空改。
_REASONING_EXEMPTION_MAX_FACTOR = 3


def reasoning_exemption_max(threshold_seconds: float) -> float:
    """某任务生效的 reasoning 豁免上限（秒）。

    `max(阈值 × 3, env NO_PROGRESS_REASONING_EXEMPTION_MAX_SECONDS)`：默认按阈值倍数推导
    （每任务随 per-skill/per-repo 阈值联动，不写死 1800）；env 提供绝对下限，运维可整体
    抬高/规整该上限，但**不接受低于阈值**（否则豁免立即等于判死，配置形同关闭）。
    """
    try:
        base = float(threshold_seconds)
    except (TypeError, ValueError):
        base = float(progress_stall_window_seconds())
    if base <= 0:
        base = float(progress_stall_window_seconds())
    _env_cap = _env_int("NO_PROGRESS_REASONING_EXEMPTION_MAX_SECONDS",
                        int(base * _REASONING_EXEMPTION_MAX_FACTOR))
    return float(max(_env_cap, base))


def classify_event(evt_type: str) -> str:
    """事件类型 → 类别（`progress` / `tool_call` / `reasoning` / `activity` / `unknown`）。

    worker 侧采集（`ProgressProbe.feed`）与 server 侧判据共用本函数，禁止各写一份集合。
    """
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
    """执行流是否仍活跃：最后一条产出距 now < 活跃窗（窗口缺省取单一来源常量）。

    事件侧（`cleanup._pending_self_report_live_seqs`）与任务侧
    （`scheduler._pending_self_report_stream_active`）都必须走这里，禁止各写 `< window`。
    传入 None（无产出/解析失败）一律不活跃——保持 #1071 的保守取舍。
    """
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
                      exemption_max_seconds=None) -> dict:
    """无进展判定唯一口径（Issue #5222）：区分 reasoning 空转 / 引擎流中断 / 有进展。

    Args:
        now_epoch: 当前 epoch 秒（缺省取真实 now；测试注入以保确定性）。
        since_epoch: 本轮执行的起点（`agent_tasks.started_at`），有效进展缺失时的计时基线。
        threshold: 该任务生效的进展窗口（秒），缺省取 `progress_stall_window_seconds()`
            （env `LIVENESS_PROGRESS_STALL_SECONDS`）；任务侧由
            `task_timeout.no_progress_timeout_sec` 覆盖链给出。
        last_activity_at / last_tool_call_at / last_reasoning_at /
        last_effective_progress_at: 四个观测时间戳（epoch 秒；None = 从未观测到）。
        exemption_max_seconds: reasoning 豁免上限（缺省按阈值推导，见 `reasoning_exemption_max`）。

    Returns:
        dict（键见 `DIAGNOSTIC_FIELD_NAMES`）；`progress_verdict` 决定调用方行为：
        `progress` = 不动作；`reasoning_idle` = 只写诊断；`stalled` = 走原判死/重派路径。

    判据（按顺序）：
        1. 有效进展年龄 < 阈值 → progress；
        2. 否则若 reasoning 仍在窗口内输出 且 有效进展年龄 < 豁免上限 → reasoning_idle（仅诊断）；
        3. 否则 stalled，细分：
           - reasoning 仍在输出但已超上限 → reasoning_idle_exhausted；
           - 无任何进展数据（连起点都没有）→ no_progress_data；
           - 执行流也超窗（无 reasoning）→ stream_silent；
           - 执行流仍在窗内但只有非进展心跳 → engine_heartbeat_without_progress。
    """
    _now = float(now_epoch) if now_epoch is not None else time.time()
    _thr = float(threshold) if threshold is not None else float(
        progress_stall_window_seconds())
    if _thr <= 0:
        _thr = float(progress_stall_window_seconds())
    _cap = float(exemption_max_seconds) if exemption_max_seconds is not None else \
        reasoning_exemption_max(_thr)

    activity_age = _age(_now, last_activity_at)
    tool_age = _age(_now, last_tool_call_at)
    reasoning_age = _age(_now, last_reasoning_at)
    progress_age = _age(_now, last_effective_progress_at)

    # 有效进展从未观测到 → 用本轮起点做基线（起点也缺失才算「无数据」，见 STALL_NO_DATA）。
    if progress_age is None:
        effective_age = _age(_now, since_epoch)
    else:
        effective_age = progress_age

    reasoning_active = stream_active(reasoning_age, _thr)

    if effective_age is None:
        verdict, kind = PROGRESS_VERDICT_STALLED, STALL_NO_DATA
    elif effective_age < _thr:
        verdict, kind = PROGRESS_VERDICT_PROGRESS, ""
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
    }


def diagnostic_fields(result: dict) -> dict:
    """从 `classify_progress()` 结果抽出可落库的诊断字段（稳定键集，追加式）。"""
    _r = result or {}
    return {k: _r.get(k) for k in DIAGNOSTIC_FIELD_NAMES if k in _r}


class ProgressProbe:
    """worker 侧逐条事件采集器（Issue #5222）：进程内的「最后工具调用 / 最后有效进展」视图。

    位置：`engine/agent.py::_execute_task_impl` 的流消费循环（所有引擎共用），对每条事件
    调 `feed(evt_type)`；判定真源仍是 DB `task_messages` 时间戳（`classify_progress` 同一
    函数），本类只做 worker 侧诊断——在有效进展首次超窗时打一条 WARNING，让 journalctl
    能区分「reasoning 空转」与「引擎流中断/卡死」，而不必等 sweeper 判死。

    约定：单一消费线程使用（与 async 生成器一致），不加锁；异常一律不外抛（采集是诊断
    旁路，绝不影响执行流）。
    """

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
        """记录一条事件（按 `classify_event` 归类后更新时间戳）。"""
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
        """当前判定结论（与 server 侧判据同一函数，阈值取该任务的生效进展窗）。"""
        _now = float(now) if now is not None else time.time()
        return classify_progress(
            now_epoch=_now, since_epoch=self.started_at, threshold=self.window_seconds,
            last_activity_at=self.last_activity_at,
            last_tool_call_at=self.last_tool_call_at,
            last_reasoning_at=self.last_reasoning_at,
            last_effective_progress_at=self.last_effective_progress_at,
        ) | {"tool_calls": self.tool_calls, "events": self.events}

    def check(self, now=None) -> dict | None:
        """跨窗检查：仅在结论变化且非 progress 时返回快照（并打一条 WARNING）。

        日志节流：同一结论每个窗口最多打一次，避免长任务刷屏。
        """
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
