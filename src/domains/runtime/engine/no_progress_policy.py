"""Issue #6792：引擎无关的停摆处置公共层，任务侧 sweeper、事件侧 cleaner 与 worker
进度探针共用同一口径；引擎（opencode/云沙箱、atomcode、codearts-acp 等）只上报原始
事件，不自行判死。

- 任务类型分档：按 ``agent_type``/``skill`` 给出基础无进展阈值（推理型 / 长耗时 /
  未归类）。
- reasoning 活跃度豁免：``REASONING_ALIASES`` 是引擎无关的 reasoning 信号单一来源，
  模型仍在流式输出时判定落在豁免态（hold），而不是判死。
- 停摆处置：``stall_disposition`` 给出 hold / redispatch / finalize；未达重派上限先重派
  并换引擎，达上限才收口。重派次数与成功率经集中观测出口暴露。
"""

from __future__ import annotations

import json
import os
import time

from src.kernel.config import log
from src.kernel.task_states import TERMINAL_TASK_STATUSES

# ── 任务类型分档 ──────────────────────────────────────────────────────────
#: 推理型任务：模型长时间流式输出，停摆主因是「reasoning 仍在但无工具产出」，
#: 由 reasoning 豁免判别，窗口保持默认量级。
TASK_TIER_REASONING = "reasoning"
#: 长耗时任务：IaC 部署 / 构建 / 集成测试可合法静默数十分钟，窗口本身要放宽。
TASK_TIER_LONG_RUNNING = "long_running"
#: 未归类任务：回落默认窗口。
TASK_TIER_DEFAULT = "default"

_REASONING_AGENTS = frozenset({"coding", "qa", "issue", "vod", "chat"})
_LONG_RUNNING_AGENTS = frozenset({"sre", "iac-sre"})
_LONG_RUNNING_SKILL_TOKENS = ("iac", "sre")

#: 常规无进展阈值（秒）：推理型与未归类任务的基础窗口，也是显式配置全未命中时的回落值。
#: 暂用值（登记见 docs/issue-6499/pending-values.md）：最小可行值是 630（阈值 − 余量
#: 恰等于 clone 窗口 600）；取 660 = 600 + 2×余量，使 `阈值 − 余量` 严格大于窗口。
#: 与 git_limits 之间无自动联动——改 clone 窗口或余量时须同步复核本值，
#: test_issue_5006 断言「生效窗口先于本阈值」兜底。
#: <undecided: 长命令静默分布与假死恢复率实测，用于确认上界>
DEFAULT_NO_PROGRESS_TIMEOUT_SEC = 660.0

#: 基础无进展阈值（秒）。长耗时任务窗口对齐慢构建可合法静默的量级；推理型与未归类
#: 任务保持默认窗口。
NO_PROGRESS_THRESHOLD_BY_TIER: dict[str, float] = {
    TASK_TIER_REASONING: DEFAULT_NO_PROGRESS_TIMEOUT_SEC,
    TASK_TIER_LONG_RUNNING: 2400.0,
    TASK_TIER_DEFAULT: DEFAULT_NO_PROGRESS_TIMEOUT_SEC,
}

#: 长耗时工具放大系数：长耗时任务的基础阈值已含放大，系数为 1；其余任务命中
#: 长命令（terraform/build/npm install 等）时按 4x 放大，避免慢构建被误杀。
LONG_RUNNING_FACTOR = 4.0
LONG_RUNNING_TIER_FACTOR = 1.0


def task_tier(task: dict | None) -> str:
    """按任务类型归类：推理型 / 长耗时 / 未归类。"""
    t = task or {}
    agent = str(t.get("agent_type") or "").strip().lower()
    skill = str(t.get("skill") or "").strip().lower()
    if agent in _LONG_RUNNING_AGENTS or any(tok in skill for tok in _LONG_RUNNING_SKILL_TOKENS):
        return TASK_TIER_LONG_RUNNING
    if agent in _REASONING_AGENTS or any(
            skill.startswith(a) for a in _REASONING_AGENTS):
        return TASK_TIER_REASONING
    return TASK_TIER_DEFAULT


def tier_no_progress_threshold(task: dict | None) -> tuple[float, str]:
    """任务类型对应的基础无进展阈值；未归类来源标记为 ``default``。"""
    tier = task_tier(task)
    label = "default" if tier == TASK_TIER_DEFAULT else f"tier:{tier}"
    return NO_PROGRESS_THRESHOLD_BY_TIER[tier], label


def long_running_factor(task: dict | None) -> float:
    """命中长耗时工具时，基础阈值之上的放大系数（按任务类型决定）。"""
    if task_tier(task) == TASK_TIER_LONG_RUNNING:
        return LONG_RUNNING_TIER_FACTOR
    return LONG_RUNNING_FACTOR


# ── reasoning 活跃度豁免（引擎无关） ───────────────────────────────────────
#: 各引擎对「模型思考」的命名归一。opencode 用 part.type=reasoning；atomcode 的
#: ``reasoning.delta`` 由 atomcode 适配层归一为 ``reasoning``；ACP 引擎上报
#: ``thinking``（``thought`` 同义）。统一视为同一 reasoning 信号，判定不依赖引擎字面量。
REASONING_ALIASES = frozenset({"reasoning", "thinking", "thought"})


def reasoning_active(diagnostic: dict | None) -> bool:
    """判定结论是否带 reasoning 活跃标记（`classify_progress` 的输出字段）。"""
    return bool((diagnostic or {}).get("reasoning_active"))


# ── 停摆处置 ──────────────────────────────────────────────────────────────
DISPOSITION_HOLD = "hold"
DISPOSITION_REDISPATCH = "redispatch"
DISPOSITION_FINALIZE = "finalize"


def stall_disposition(progress: dict | None, *, requeues: int, limit: int) -> str:
    """停摆处置：reasoning 仍在流式 → 只留诊断；否则先重派，达上限才收口。"""
    if reasoning_active(progress):
        return DISPOSITION_HOLD
    if int(requeues or 0) >= int(limit or 0):
        return DISPOSITION_FINALIZE
    return DISPOSITION_REDISPATCH


def _parse_engine_ids(task: dict | None) -> list[int]:
    t = task or {}
    raw = t.get("pool_engine_ids")
    if raw in (None, ""):
        raw = t.get("engine_runtime_ids")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return []
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[int] = []
    for v in raw:
        try:
            iv = int(v)
        except (TypeError, ValueError):
            continue
        if iv > 0:
            out.append(iv)
    return out


def select_switch_engine(task: dict | None, from_runtime_id, attempt: int = 1,
                         claimable=None) -> int:
    """重派时从任务显式圈定的引擎集合里选一台不同于上一轮的引擎。

    ``claimable`` 传入候选可认领谓词（在线健康、未熔断）时先过滤；选不到不同于上一轮
    的可用目标即返回 0，交回原「广播/任领」派发路径，避免把任务钉到离线/熔断引擎上等
    stale 硬窗口。任务未带显式引擎集合时同样返回 0，由服务端自行派发。
    """
    ids = _parse_engine_ids(task)
    if not ids:
        return 0
    if claimable is not None:
        ids = [i for i in ids if claimable(i)]
    _from = int(from_runtime_id or 0)
    candidates = [i for i in ids if i != _from]
    if not candidates:
        return 0
    _idx = (int(attempt or 1) - 1) % len(candidates)
    return int(candidates[_idx])


# ── 可观测：重派计数与成功率 ───────────────────────────────────────────────
def record_redispatch(*, engine_switched: bool) -> None:
    """重派计数（集中 registry：`insight.observability.NO_PROGRESS_REDISPATCH_TOTAL`）。"""
    try:
        from src.domains.insight.public import record_no_progress_redispatch
        record_no_progress_redispatch(bool(engine_switched))
    except Exception as e:  # noqa: BLE001 - 指标不可用不得阻断停摆处置，但必须留痕
        log.debug(f"no_progress: record_redispatch metric failed: {e}")


#: 成功率是聚合值，按窗口周期性刷新到 Gauge，避免每次扫描都做全表聚合。
#: 五源：① 代码默认 300.0  ② 环境变量 GRAPE_SUCCESS_METRIC_REFRESH_SEC
#: ③ 配置文件（未接入） ④ CLI flag（未接入） ⑤ 运行时覆盖（未接入）
#: <undecided: 需要 agent_tasks 聚合耗时 P50/P95 分布 + Gauge 时效容忍度测量>
_SUCCESS_METRIC_REFRESH_SEC = float(
    os.environ.get("GRAPE_SUCCESS_METRIC_REFRESH_SEC", "300.0")
)
_success_metric_refreshed_at = 0.0


def refresh_redispatch_success_metric(now: float | None = None) -> None:
    """把重派成功率刷新到集中 Gauge（节流；统计口径见 ``redispatch_success_stats``）。"""
    global _success_metric_refreshed_at
    now = time.time() if now is None else float(now)
    if now - _success_metric_refreshed_at < _SUCCESS_METRIC_REFRESH_SEC:
        return
    _success_metric_refreshed_at = now
    rate = redispatch_success_stats().get("rate", 0.0)
    try:
        from src.domains.insight.public import (
            set_no_progress_redispatch_success_ratio,
        )
        set_no_progress_redispatch_success_ratio(rate)
    except Exception as e:  # noqa: BLE001 - 指标不可用不得阻断扫描
        log.debug(f"no_progress: refresh success metric failed: {e}")


def redispatch_success_stats(cursor=None, task_id_prefix: str | None = None) -> dict:
    """重派任务的成败统计：分母只取已达终态的重派任务，成功率 = completed 占比。

    识别依据是 tasks.errors 当前仍保留 ``NO_PROGRESS_REQUEUE``：errors 只保留有限槽位，
    更早的重派标记可能被后续诊断挤出，故统计口径是「当前 errors 仍保留该码的终态任务」。
    ``complete_task`` 在整列重建终态诊断时并入既有重派标记，重派后收尾不会再把它抹掉。
    未达终态的（queued/running 等）仍在飞，计入分母等于把「尚未跑完」当成失败。
    ``task_id_prefix`` 把统计限定在一个任务命名空间（测试/单场景观测），不传则统计全量。
    ``errors LIKE`` 扫全表，聚合由 ``refresh_redispatch_success_metric`` 按节流周期触发，
    不在每次扫描时执行。
    """
    placeholders = ",".join("?" for _ in TERMINAL_TASK_STATUSES)
    where = f"errors LIKE '%NO_PROGRESS_REQUEUE%' AND status IN ({placeholders})"
    params: list = list(TERMINAL_TASK_STATUSES)
    if task_id_prefix:
        where += " AND id LIKE ?"
        params.append(str(task_id_prefix) + "%")
    sql = ("SELECT "
           "SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END), COUNT(*) "
           f"FROM agent_tasks WHERE {where}")
    try:
        if cursor is None:
            from src.kernel.session_manager import db, db_lock
            with db_lock:
                c = db.cursor()
                try:
                    row = c.execute(sql, tuple(params)).fetchone()
                finally:
                    c.close()
        else:
            row = cursor.execute(sql, tuple(params)).fetchone()
        succeeded = int((row or (0, 0))[0] or 0)
        total = int((row or (0, 0))[1] or 0)
    except Exception:
        return {"redispatched": 0, "succeeded": 0, "rate": 0.0}
    rate = round(succeeded / total, 4) if total else 0.0
    return {"redispatched": total, "succeeded": succeeded, "rate": rate}
