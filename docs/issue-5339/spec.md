# Issue #5339 Spec — A2A 活跃去重冲突返回可读原因与恢复建议

## 目标
同 issue + 同 agent 已有 running 事件时，`/api/a2a` 冲突响应自解释：调用方一次读到冲突原因、冲突事件标识与可执行恢复方式；CLI 不再只显示 `request failed`。

## 范围
- 服务端：`src/domains/runtime/routes/webhook.py` 的 A2A 跳过/409 响应。
  - `suggested_actions`：`queue=true`、`allow_queue=true`、`idempotency_key` 三条结构化建议，含参数与预期返回。
  - `dedup_reason_code=duplicate_active_event`：活跃去重的机器可读原因码。
  - `message` / `reason_code` / `suggested_actions` 同步进 `detail`，兼容仅解析 `detail` 的存量 CLI。
- 测试：新增 `tests/runtime/test_issue_5339_a2a_dedup_recovery.py`。

## 不在范围
- 改变既有 409/200 状态码语义（沿用 A14：#4811/#5050/#4854 口径）。
- 修改 grape-cli 独立仓源码；服务端通过 detail 镜像满足存量 CLI 展示。
- grape-skills runbook 补充（另仓）。

## 验收
- [ ] 活跃冲突 409 含非空 message、冲突事件 seq、`dedup_reason_code` 与 `suggested_actions`。
- [ ] `detail.message` 与顶层 message 一致，CLI 输出可见。
- [ ] 按 `queue=true` 建议重试返回 `skipped=queued` 且 `queue_seq>0`。
- [ ] 既有 #5119/#4811/#2555/#4922/#1667 相关用例不回归。
