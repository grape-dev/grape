"""Issue #4742：chat 队列未认领指标（grape_chat_queue_unclaimed_total{outcome}）。

背景（2026-11-27 现场，Issue #4742）：chat 任务入队后空绑定排队无上界，worker
迟到 172s 才认领——「已排队但无人认领」只能靠用户侧无回复倒推，无任何计数器。
收敛段（engine/service._check_stale_queued_tasks 的空绑定 chat 段）在这里计数：

    grape_chat_queue_unclaimed_total{outcome}   Counter
        outcome=stale_wait    超阈值仍无人认领但目标引擎可认领（满槽/慢消费，告警信号）
        outcome=stale_failed  超阈值且目标引擎不可认领 → 任务收敛失败（可读原因落 errors）

与「环境准备失败（凭据注入）」口径可区分：本计数器只表达**排队未认领**，凭据/
env 注入失败不在此计数（worker 侧另有日志与任务 errors），且失败原因在
agent_tasks.errors 带 `[chat_unclaimed]` 前缀，检索/告警两路都不混用。

收集器定义在 kernel（kernel 不依赖 domains），由 insight 域 registry 调
``install(registry)`` 注入，口径与 ``claim_metrics`` / ``db_lock_metrics`` 一致。
install 前全部 no-op（worker 包不带 prometheus_client 也能 import）。
"""
from __future__ import annotations

from typing import Any

# ===== 收集器（install 前为 None，调用点全部 no-op）=====

_UNCLAIMED: Any = None
_INSTALL_REGISTRY: Any = None


def install(registry: Any) -> None:
    """把 chat 队列未认领指标注册到 prometheus_client CollectorRegistry（按 registry 幂等）。

    同一 registry 二次调用捕获 ``ValueError`` 直接返回（保留已绑定的收集器）；
    换 registry（测试常见）则重新绑定，避免旧 registry 的计数继续被读到
    （与 claim_metrics.install 同口径）。
    """
    global _UNCLAIMED, _INSTALL_REGISTRY
    from prometheus_client import Counter

    if _INSTALL_REGISTRY is registry and _UNCLAIMED is not None:
        return
    try:
        _new = Counter(
            "grape_chat_queue_unclaimed_total",
            "Chat queue tasks unclaimed past HEALTH_STALE_QUEUED_THRESHOLD, "
            "by outcome (stale_wait=engine claimable / stale_failed=converged) "
            "(Issue #4742).",
            ["outcome"],
            registry=registry,
        )
    except ValueError:  # pragma: no cover - 同一 registry 重复注册（幂等）
        return
    _UNCLAIMED = _new
    _INSTALL_REGISTRY = registry


def record_unclaimed(outcome: str) -> None:
    """记一次「chat 任务超阈值未认领」（outcome ∈ {stale_wait, stale_failed}）。"""
    if _UNCLAIMED is None:
        return
    try:
        _UNCLAIMED.labels(outcome=str(outcome or "unknown")).inc()
    except Exception:
        pass


# 收敛扫描周期（秒），**单一出处**：`src/api/server_tasks._reap_stale_loop()` 每
# STALE_SCAN_INTERVAL_S 秒调一次 `reap_stale_runtimes()`，后者内部调
# `_check_stale_queued_tasks()`（该函数在 engine/service.py）。常量放在 kernel 侧、
# 由 api 侧引用（单向依赖 api → kernel，避免环）。
STALE_SCAN_INTERVAL_S = 60

# 进程级去重集合：同一任务在同一个 outcome 上只计一次（FIFO 淘汰，容量有界）。
# 背景（Issue #4742 复审）：收敛段每轮扫描都会重新看到仍 queued 的任务，逐轮 inc() 会让
# Counter 变成「扫描轮次 × 停留任务数」，按任务数设告警阈值必然失真。
#
# 容量出处（架构守护 B2 / Gate 6：数值必须落到五源之一，且推导前提与实跑一致）：
#   ① 覆盖窗口 = _SEEN_ROUNDS × STALE_SCAN_INTERVAL_S = 8 × 60s = 480s。
#      480s 取「4 × 排队年龄阈值」：_STALE_QUEUED_THRESHOLD 默认 120s
#      （engine/service.py，HEALTH_STALE_QUEUED_THRESHOLD），即一个任务被判 stale 的
#      4 个阈值周期内，无论被扫描到几轮都只计一次。
#   ② 单轮任务上限 = 平台吞吐业务要求 × 扫描周期 = 50tps × 60s = 3000。
#      50tps 是 Issue #2403 原文的 A3「新增接口性能不低于 50tps」（五源之⑤明确业务要求，
#      取自仓库内需求原文，不是本 PR 自定）。一个扫描周期内可能新进队列的任务数 ≤ 50tps×60s。
#      注：A3 是「服务能力下限」，此处当作「入队到达率上限」使用 —— 方向偏安全：
#      真实到达率若更高，集合会提前淘汰 → 指标口径漂移（可能高估重复计数），但不丢任何任务数据。
#   ③ 容量 = 窗口 × 吞吐上限 = 480s × 50tps = 24000（等价于 8 轮 × 3000/轮）。
#      内存：实测单键 194B（outcome 短串 + task_id 元组）× 24000 ≈ 4.7MB/进程，
#      用例用 sys.getsizeof 实测断言满载 ≤ 6MB（留 25% 余量，不按估算值写）。
# 已知近似（诚实登记，别当承诺读）：超出 480s 窗口仍 queued 的任务被淘汰后会再计一次——
# 本指标问的是「下不来的任务数」的**量级**，不是精确去重集合；按窗口读图不可外推到更长时段。
# 不引入新配置项：预算变了改这里的分量，测试会跟着红，不会静默漂移。
_ENQUEUE_TPS_BUDGET = 50  # Issue #2403 A3：新增接口性能不低于 50tps
_SEEN_ROUNDS = 8
_SEEN_PER_ROUND = _ENQUEUE_TPS_BUDGET * STALE_SCAN_INTERVAL_S  # 3000/轮
_SEEN_MAX = _SEEN_ROUNDS * _SEEN_PER_ROUND  # 24000
_seen: dict = {}


def record_unclaimed_once(outcome: str, task_id: str) -> None:
    """同一 (outcome, task_id) 只计一次；语义 = 「有过多少个任务在该 outcome 上下不来」。

    进程级去重（重启后重新计数），容量上限 _SEEN_MAX 按插入顺序淘汰最老的键：
    长期运行不会无限增长；被淘汰的老任务若仍在 queued，会再计一次（可接受，
    因为此时它已经成为新的「当前未认领」样本）。
    """
    key = (str(outcome or "unknown"), str(task_id or ""))
    if key in _seen:
        return
    if len(_seen) >= _SEEN_MAX:
        try:
            _seen.pop(next(iter(_seen)))
        except Exception:
            pass
    _seen[key] = None
    record_unclaimed(outcome)
