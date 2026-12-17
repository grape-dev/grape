# Spec: Issue #7159 — stalled 判定执法闭环（心跳存活零进展的回收与幂等重派）

> 完整需求与验收以 Issue #7159 评论《Spec Document》为准；本文记录实现基线。
> 目标分支：`dev-liufei`；base_sha=`bb7b4cdd`（派发快照）。

## 问题

`#6679` 的 coding 任务认领后卡死 2h+：进展看门狗 3 次判 `stalled`
（`kind=engine_heartbeat_without_progress`），心跳每 15s 存活，任务状态始终 `running`，
`task_stuck` 告警 firing 1.7h 无终态。代码事实两条：

- `scheduler._sweep_no_progress_tasks` 的执法门 `not (no_activity and not _heartbeat_alive)`
  在心跳存活时直接跳过——判据判了死，执法永远不进入。
- `cleanup._pending_self_report_live_seqs` 同样把「心跳仍新鲜」当无条件豁免。

心跳只证明进程活着（`liveness.KNOWN_EVENT_TYPES` 注释即此口径），却被当成了「有进展」。
于是「零有效进展但心跳存活」是执法闭环上的盲区，且与引擎无关（codearts/opencode/atomcode
同等中招）。

## 目标

心跳存活但零有效进展的任务/事件，按阈值自动回收并按幂等规则重派，达上限收口
`failed(reason=no_progress)`；`task_stuck` 随执法动作收敛；判据任务侧与事件侧同源。

## 范围

- In：`liveness` 执法到期判据、任务侧执法门与计数落库、事件侧活跃探针共用判据、测试。
- Out：引擎内部执行逻辑；新增表/DDL；非 stalled 类失败规则。

## 验收

1. 心跳存活 + 零进展达阈值后自动回收重派（三引擎同结论），不再长期 `running`。
2. 重派保留 `pool_tag`/`pool_agent_type`；旧执行代次重复调用不重复重派（CAS）。
3. 重派达上限收口 `failed(no_progress)`，事件同事务收敛终态。
4. 心跳存活零进展的 `running` 事件可被事件侧回收，`task_stuck` 收敛/终态。
5. 真长推理在豁免窗内不误杀；既有 NO_PROGRESS/stalled 用例全绿。