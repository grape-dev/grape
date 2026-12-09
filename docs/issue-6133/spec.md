# Spec: Issue #6133 — QA infra 中断 verdict 归一化

## Objective

QA 审查会话因基础设施中断（沙箱驱逐 SIGHUP / `cause=sandbox_evict` / 失败哨兵
`exit_code=-1`）终止时，归一化为可重试的 `infra_error`，不落 `verdict=fail`，
不触发 coding 整改式重派。

## Scope

- In scope：QA verdict 归一化前置 infra 终止信号识别；结构化原因码；
  coding 派发/重派消费侧区分 infra 与真实 fail；result 保留 cause/duration。
- Out of scope：沙箱驱逐本身修复；正常审查失败语义变更；#6124/#6128。

## Acceptance Criteria

- [ ] SIGHUP / sandbox_evict / exit_code=-1 终止 → 可重试 `infra_error`，非 fail。
- [ ] infra 中断不触发 coding 整改式重派（watchdog/patrol/A2A 门禁明确区分）。
- [ ] event result 保留 `cause` 与 `duration` 供回溯。
- [ ] 无 review finding + infra 中断输出结构化原因码（如 `infra.sandbox_evict`）。
- [ ] 有真实 review finding 时优先按审查结论归一，正常失败不受影响。
- [ ] 现有测试通过，新增测试覆盖 infra 归一化与重试分支。