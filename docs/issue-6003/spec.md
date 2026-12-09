# Spec: Issue #6003 — A2A dispatch 阶段失败自动补偿与入口字段校验

> 基线：weekly-mys | 优先级：P1 | 类型：bug

## Objective

消除「A2A 事件创建成功、dispatch 阶段失败后直接置 failed，交办静默丢失」：

1. handoff 入口对 payload 必填字段（agent / repository / account / issue_number / context）做前置校验，缺失返回字段级可读错误，不创建半成品事件；
2. 事件已创建而 dispatch 阶段异常时，按 `idempotency_key` 自动补偿恰好一次；成功则不判失败，下游正常领取并最终收敛 completed；
3. 补偿用尽仍失败时，事件 `result` / `failure_info` 落 `phase=dispatch`、异常摘要、「需人工重派」标记与建议重派命令。

## In Scope

- `POST /api/a2a` 入口字段校验；
- `agent/handoff` listener 的 dispatch 失败/异常自动补偿一次；
- 失败终态的 result / failure_info 诊断增强。

## Out of Scope（仅回归不重做）

- #418 / #368 已覆盖的「派发失败裸置 failed、事件零诊断」通用治理；
- #2741 已实现的 failed/cancelled 幂等键手动重派语义；
- 显式 direct/legacy 派发（`run_a2a_dispatch` 非 plugin 分支）与 webhook 入口启动
  异常的自动补偿：本期**仅覆盖 plugin 事件驱动 `agent/handoff` listener**。上述
  路径只落 failed +「需人工重派」诊断，不自动补偿，也不得渲染「自动补偿已用尽」。

## Acceptance Criteria

- [x] 缺必填字段返回字段级可读错误，事件不落库；
- [x] dispatch 失败自动补偿一次，补偿成功事件保持 running 并由下游收敛 completed；
- [x] 两次均失败时 result/failure_info 含 phase、异常摘要、「需人工重派」、建议命令；
- [x] 未尝试补偿的路径（blocked/unknown/入口异常）保留「需人工重派」但不声明「自动补偿已用尽」；
- [x] 同一事件重复进入只自动补偿一次；
- [x] #2741 幂等语义不回退；现有回归测试通过。

## Compatibility

- account 保留 #1668/#1819 语义：payload 显式声明 account（含空串/非法值）走原解析链 + ACCOUNT_MISSING 告警；仅完全未声明且解析为空时按缺字段拒绝。
- context 接受字符串/对象/数组（复用 `kernel.a2a_context._ctx_text`）。
