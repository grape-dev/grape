# Plan: Issue #6003

## 实现路径

1. 入口校验：新增 `src/domains/runtime/engine/a2a_entry_validation.py`，纯函数返回 `[{field, reason}]`；`a2a_endpoint` 在 account 解析后调用，缺字段抛 400 `missing_required_fields`，事件不创建。
2. 自动补偿：新增 `src/domains/runtime/engine/a2a_dispatch_compensate.py`，以事件 payload `_a2a_dispatch_compensation` 标记在 db_lock 内原子 claim，保证恰好一次；`_on_handoff_dispatch` 对 failed/exception 分支重试 `dispatch_node` 一次。
3. 诊断落盘：`_record_dispatch_not_confirmed` 的 diag 增 `manual_redispatch_required` / `suggested_command` / `compensation`；`_fail_event` 将标记写入 result 文本，并透传 failure_info；`failure_info.py` 增加字段读写。
4. 测试：新增 `tests/runtime/test_issue_6003_a2a_dispatch_compensation.py` 覆盖三类验收 + blocked 未补偿语义 + 重复进入只补偿一次；回归 #418/#476/#544/#2248/#2741 相关用例。
5. 边界：自动补偿只覆盖 plugin 事件驱动 `agent/handoff` listener；direct/legacy 与入口启动异常只诊断 + 人工重派。

## 关键决策

| 决策 | 选择 | 理由 |
|---|---|---|
| 补偿次数 | 恰好 1 次 | 需求收敛；避免风暴，失败转人工 |
| 判重维度 | 事件 payload 标记 + idempotency_key | 复用 #2741 幂等键审计维度，防同事件双补偿 |
| account 校验 | 仅未声明且解析为空时拒绝 | 保持 #1668/#1819 既有合法调用不回归 |
