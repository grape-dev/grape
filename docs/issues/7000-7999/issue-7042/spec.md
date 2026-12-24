# Spec: Issue #7042 — beta-apply/send-code 失败契约与可观测性收敛

存档副本：完整 Spec 由 issue agent 发布于 Issue #7042 评论（评论 210565654），本文件为开发依据。

## Objective
把 send-code 失败契约统一为「限流 429 / 上游与落库故障 503 + `Retry-After`」，补齐结构化失败日志、
进程内熔断与失败原因指标。消除 mgmt 自返 502 风暴，故障期快速失败且不放大请求量。

## 现状（基线 dev-liufei，代码实证）
- `routes/settings.py` 的 `_SERVER_FAULT_ERROR_CODES` 把 `CODE_SEND_FAILED` 映射为 502，与
  `auth/verification.send_failure_status()` 的 503 同码不同状态——beta-apply 链路自返 502 的来源。
- `auth/email_service.py` 把 SMTP/Resend 异常吞成 `False`，无 provider / 下游状态码 / 异常类型。
- 无熔断、无 in-flight 上限；发信同步在请求路径内，故障期叠加客户端重试占满线程池。
- `kernel/beta_apply_metrics.py` 只有 `result` 维度，缺「为什么失败」。

## 需求（范围）
1. `auth/verification.py`：唯一失败映射源，产出 `(status, detail, headers)`；5xx 默认
   `Retry-After=30`（verdict 显式 `retry_after` 优先），429 仍写 `detail.retry_after`；未知错误码统一 503。
2. `routes/settings.py`：删除 `_SERVER_FAULT_ERROR_CODES` / `_RATE_LIMIT_ERROR_CODES`，beta-apply
   改走统一映射。
3. `routes/grape_auth.py` + `auth/email_change.py`：register / reset_password / set_password /
   change_email / delete_account / unlock_account / oauth_associate 同口径，5xx 带 `Retry-After`。
4. `auth/email_service.py`：发信返回 provider / downstream_status / 异常类型的结构化结果，bool 兼容。
5. `auth/send_guard.py`（新增）：进程内熔断（失败阈值 / 冷却 / 半开单探测）与 in-flight 上限。
6. `kernel/beta_apply_metrics.py`：新增失败原因维度计数器。
7. 单测与既有用例更新。

## 不在范围
- 无 schema / DDL / 迁移，不改 `configs/table_ownership.json`。
- 不做共享下游健康探针与告警阈值（insight 域，另立 Issue）。
- 不改网关 / nginx，不引入分布式熔断或新外部依赖。
- 不改正常发码、`email_configured=False`、限流 429 的既有行为。

## Acceptance Criteria
- [ ] 同一 verdict（`CODE_SEND_FAILED` / `CODE_STORE_FAILED` / `RATE_LIMITED`）在 beta-apply 与
      register / reset_password / set_password / change_email / delete_account / unlock_account /
      oauth_associate 返回同一状态码（503 / 503 / 429）。
- [ ] 所有 send-code 5xx 带 `Retry-After`（默认 30，verdict 优先）；429 仍带 `detail.retry_after`。
- [ ] 失败日志含 scene / error_code / reason / provider / downstream_status / 异常类型，且不含
      provider 响应原文与客户端可控明文（邮箱）。
- [ ] 连续失败达阈值后熔断打开，后续请求不调用邮件下游（mock 计数为 0）；冷却后半开单探测，
      成功恢复、失败重开；in-flight 超限快速失败。
- [ ] `email_configured=False`、正常发码、限流回归不变；`test_issue_4481_beta_apply_email.py`、
      `test_issue_6292_send_code_distinction.py` 更新后通过。
- [ ] 指标可查询 `grape_beta_apply_send_code_failure_total{reason=...}`，reason 取值有界；全部现有测试通过。

## 风险
| Risk | Impact | Mitigation |
|---|---|---|
| 502→503 改变客户端行为 | Med | 503 可重试且带 Retry-After；更新契约测试 |
| 熔断误伤其它发码场景 | Med | 仅真实下游失败计数；限流先行；半开快速恢复 |
| 全局熔断状态测试串扰 | Low | 提供 `reset()` 测试钩子，用例隔离 |
| 日志泄露收件人/响应 | Low | 不打印响应原文，只打印 scene 与下游状态码 |