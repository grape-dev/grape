# Issue #6390 实施方案：A2A 进入的 coding 无关联 PR 判零交付

## 根因
`delivery_verify.delivery_verify_applies` 只覆盖默认核实清单（`atomcode-bug-fix`）。
A2A 派发进入的 coding 任务 skill 为 `coding-cli-1` 等清单外工作流，`applies=False`
直接放行，于是零交付（未提交/未建 PR）仍被记为 completed。

## 改动
- `delivery_verify.py`
  - 新增 `is_a2a_entered(event_type)`（`event_type=a2a_event`）。
  - `delivery_verify_applies` / `verify_coding_delivery` /
    `verify_coding_delivery_safe` 增加 `entered_via_a2a`：A2A 进入的 coding
    不受 skill 清单限制。
  - 无关联 PR 时按入口分型：A2A → `zero_delivery`（附 `next_step`）；
    非 A2A 维持 `no_linked_pr`。
  - 结构化错误项与展示文案携带 `next_step`，给出可操作下一步。
  - `verify_task_delivery` 读取任务 `event_type` 传入同一入口。
- 调用方统一传 A2A 标志，仍走同一核实入口：
  - `service.complete_task`（远程 Worker 收尾）与 `service.enrich_task_on_late_report`；
  - `direct_executor._execute_agent_inner`（direct 收尾）；
  - `transient_retry` 经 `verify_task_delivery`。
- 已交付（存在关联 PR）、非 A2A 且未命中清单、PR 订阅伪 id 均维持原路径。

## 测试
`tests/runtime/test_issue_4440_delivery_verify.py` 新增
`TestA2AEnteredZeroDelivery`：单元 / Worker / direct 三路覆盖零交付、已交付、
非 A2A 无 PR 三类边界；原“未命中清单行为不变”用例改用非 A2A 事件类型，
隔离本次 A2A 语义变更。