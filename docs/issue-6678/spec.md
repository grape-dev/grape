# Spec: Issue #6678 — autopilot 任务的 event_seq 落在 9e8 合成域

## Objective

让 `event_seq` 自带域标识：任务视图回传 `seq_domain`；`events detail` 对不在
live 域的序号返回可区分的 404 字段，而非笼统「事件未找到」。`autopilot-*` 定时
任务的 `agent_tasks.event_seq` 采用 `AUTOPILOT_EVENT_SEQ_BASE + autopilot_executions.id`
高位合成域，与 events 表 live 序号属两套命名空间，巡检按序号下钻无法区分
「不存在」与「在另一域」。

## Scope

In scope：任务视图（`/api/runtime/tasks/{id}/detail`、`/api/tasks/current`、
`/api/runtime/runtimes/{id}/tasks`）新增 `seq_domain` 与 `no_seq_mapping`；
`/api/events/detail/{seq}` 的「无行」分支新增 `seq_domain` /
`seq_domain_not_live` / `seq_domain_not_live_reasons`，HTTP 404 状态码不变。

Out of scope：不改 `event_seq` 数值与生成规则；不改 events 表结构；不改非 live
域的写入侧归零与 `agent_tasks` 迁移（由 #6617 承接）；不改 grape-cli 客户端参数。

## Criteria

- `seq_domain`：`autopilot`（>= 9e8 合成域）/ `live`（正数 live 域）/ `none`；
  仅 `event_seq == 0` 时 `no_seq_mapping=true`。
- autopilot 序号 `events detail` → 404 且 `seq_domain_not_live=true`，
  `seq_domain_not_live_reasons` 含枚举 token `autopilot_seq_not_in_live_domain`。
- live 序号行为不回退，仍 `seq_scope=live`。
- 判据复用 `issue_ident.is_autopilot_event_seq`，不另写阈值。
- 现有测试全绿，新增用例覆盖上述场景。