"""云沙箱台账状态词表——`grape_t_cloud_sandboxes.state` 与 worker JSONL 账本的唯一来源。

kernel 不得 import domains（check-arch R1），而「这行台账是否仍占着 provider 槽位」同时被
worker 账本（``domains/runtime/agents/sandbox/ledger.py``）与主控对账 sweeper
（``domains/runtime/engine/sandbox_orphan_sweep.py``）判定。词表落 kernel 后两处引用同一份，
任一侧新增状态都同时出现在另一侧，不会静默落空分支。

任务侧词表不在这里：``agent_tasks.status`` 的唯一来源是 ``src/kernel/task_states.py``。
"""
from __future__ import annotations

# 箱可能仍存活：占着 provider 槽位，靠续租证明活着
LIVE_SANDBOX_STATES = frozenset({"creating", "running"})

# 箱可能仍存活且待重试杀箱（槽位已按泄漏归还，但平台箱未确认销毁）
KILL_RETRY_SANDBOX_STATES = frozenset({"kill_failed"})

# 需要动作的未终结行：worker 账本的「收割候选」正是这两类的并集
RECLAIMABLE_SANDBOX_STATES = frozenset(LIVE_SANDBOX_STATES | KILL_RETRY_SANDBOX_STATES)

# 已终结：槽位已归还，不再产生动作。
# ``stale`` 是被同 task 新箱取代的历史行；``orphaned`` 是凭据吊销后保留的历史行
# （settings.py 明确 records preserved as orphaned，无删除路径）。
TERMINAL_SANDBOX_STATES = frozenset({"killed", "lost", "stale", "orphaned", "setup_failed"})

# 沙箱确定死亡（desync 判据信号）。不含 ``stale``（正常取代态）与 ``kill_failed``
# （仅杀箱待重试）——按它们触发 desync 会把重试后真实在跑的任务误杀（#4371）。
ABNORMAL_TERMINAL_SANDBOX_STATES = frozenset({"killed", "lost"})

# 终态中仍需动作的行：desync 收敛 + 杀箱重试
ACTIONABLE_TERMINAL_SANDBOX_STATES = frozenset(
    ABNORMAL_TERMINAL_SANDBOX_STATES | KILL_RETRY_SANDBOX_STATES)