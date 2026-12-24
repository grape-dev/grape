# Plan: Issue #4522 — 本机引擎收尾段「事件终态先行」顺序修复

> 上游 Spec：`docs/issue-4522/spec.md`（Issue #4522 评论 comment id 204365246）。

## 根因

`direct_executor._execute_agent_inner` 收尾段先 `update_task_status`（任务终态）、
后 `update_event_complete`（事件详写终态）。任务终态写入在事务内触发
`_cascade_event_terminal`（service.py），此时事件仍活跃（running）→ 被提前收敛成
「回报丢失补偿」：`report_missing=1` + `cascade_reason=report_missing_backfilled`。
随后的 `update_event_complete` 命中 event_store 的「已终态 → skip overwrite」防重保护，
真实 `agent_logs` / `structured_output` 整体丢弃。

worker 路径（`complete_task`）顺序本就正确：详写事件终态 → 写任务终态。

## 方案（A 必做 + B 建议；C 不做）

### A：收尾段调序（direct_executor.py）

`update_event_config` + `update_event_complete` 提到 `update_task_status` / `_update_direct_task`
之前。事件先带真实 payload 落终态 → 任务终态事务内的级联按既有语义 no-op（事件已终态），
不再误置补偿标记。

异常分支（Spec Risks）：事件详写失败（抛错或内部吞异常未落库）时**先撤 B 档短路标记再写
任务终态**，让级联兜底把事件收敛（真实丢报口径），任务终态写入不回退、不丢失。

### B：级联短路（cascade.py + service.py `_cascade_event_terminal_impl`）

新增进程内「同 task 详写终态提交中」标记（`cascade.detailed_terminal_begin/end/
is_detailed_terminal_in_progress`）。direct_executor 收尾段全程持有该标记；
`_cascade_event_terminal_impl` 入口检测到标记即短路返回 `CASCADE_SKIPPED`（不写补偿）。
`update_task_status` / `converge_event_to_task` 的终态原子收敛门（#5166）在标记存在时
同样让位，避免把「级联让位」误判成收敛失败而回滚重试。真实丢报
（sweeper/timeout/converge，无详写在途）无标记，不受影响。

### C：回滚补偿标记（不做，评估结论）

A+B 落地后，新事件不会再被误置 `report_missing`；标记仅剩真实丢报路径会置位，
口径本就正确，无需回滚。存量误置数据修复属 sweeper 口径独立单（Out of Scope）。

### 保留项

- event_store「已终态 → skip overwrite」防重语义：保留（正确设计，误置源于调用顺序）。

## 测试 seam

- 行为级（高 seam）：`direct_executor._execute_agent_inner` 全链路（伪 stream 驱动，真
  events/agent_tasks 表），断言完成后 `report_missing=0`、`cascade_reason=''`、`agent_logs`
  落库、任务终态正确。
- 源级守卫：`inspect.getsource(_execute_agent_inner)` 断言 `update_event_complete` 先于
  `update_task_status`（沿用 #3482 源码顺序断言模式，防顺序回退）。
- B 档单测：标记持有期间级联短路（事件保持活跃、任务终态照常）；撤标记后可收敛。
- 异常分支：事件详写抛错 → 任务终态仍写入、级联兜底收敛事件。

## 影响面

- `src/domains/runtime/engine/direct_executor.py`（收尾段调序 + 标记持有点）
- `src/domains/runtime/engine/cascade.py`（标记登记表，新增）
- `src/domains/runtime/engine/service.py`（`_cascade_event_terminal_impl` 短路 + 原子收敛门让位）
- `tests/runtime/test_issue_4522_event_terminal_first.py`（新增）

回归门禁（AGENTS.md §6）：`tests/runtime/test_issue_3482_workspace_order.py`、
`test_issue_2245_git_writable.py`、`test_repogit.py` + 587/1938/3877/4350/5166/6869 级联族
+ `make lint` + `scripts/check-arch.py`。