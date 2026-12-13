# Plan: Issue #6696

## 实现路径

1. 新增 `src/domains/runtime/agents/termination_attribution.py`：进程侧采集/判定模块
   （读 `/proc` 与升级标记文件，不读任务库）。
   `returncode < 0` 时映射信号，采集 worker 上下文（升级窗口标记、`oom_score`、
   父进程链、worker 版本），输出 `termination_source` / `recoverable`。
2. `agents/executor.py`：done 事件新增 `termination_attribution`，随负数退出码上报。
3. `agents/failure_info.py`：`failure_info_for_exit` 从 `error_frames/errors` 提取归因，
   写入 `failure_info`（`termination_signal` / `termination_source` / `worker_context` /
   `recoverable`），并把一行归因摘要并入 message；`parse_failure_info` 读侧保留。
4. `engine/agent.py`、`engine/direct_executor.py`：将归因帧并入上报的 `task_errors`，
   失败摘要附归因摘要。
5. 新增 `src/domains/runtime/engine/termination_redispatch.py`：收口判定。
   可恢复来源在 `attempts < 1` 时回队同一任务/事件（`attempts+1`），判定条目落
   `TERMINATION_REDISPATCH`；回队后 `queued` 或 `attempts` 达上限即去重；
   升级窗口/不可恢复/耗尽只记原因不重派。
6. `engine/service.py`：`complete_task` / `fail_task` 在 `exit_code < 0` 时调用判定；
   重派成功即跳过终态写入，跳过/耗尽则继续判死且归因与判定条目一并落 errors。
7. 测试：`tests/runtime/test_issue_6696_termination_attribution.py`。

## 关键决策

| 决策 | 选择 | 理由 |
|---|---|---|
| 归因存储 | 扩展 errors / failure_info 字段 | 与既有 unknown_termination 读取路径兼容 |
| 重派载体 | 复用任务行与事件（requeue） | 沿用既有幂等回队机制，不新建派发链路 |
| 可恢复白名单 | silent_timeout_sigterm | upgrade_restart 只在升级窗口内产出且窗口内一律抑制重派，由升级流程自身恢复；external_kill 属人工/外部介入 |
| 窗口抑制 | 升级标记/环境变量/父进程链 | 避免批量升级期重派风暴 |
| 幂等 | 任务状态（回队后 `queued`）+ `attempts` 上限 | 半截产物不重复提交，迟到重复上报不再回队 |

## 边界

- 无归因帧（旧 worker）时返回 None，既有恢复链路行为不变。
- 升级窗口内只记录跳过原因，仍按失败终态收口。