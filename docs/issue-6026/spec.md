# Spec: Issue #6026 — 上游账号安全策略拦截回帖不再静默

## Objective

上游平台以账号安全策略拒绝回帖（HTTP 400，需邮箱验证 / 两步验证 / 绑定第三方账号）时：

1. 归类为结构化错误码 `ACCOUNT_SECURITY_BLOCKED`，`retryable=false`，不进入普通重试；
2. 失败写入 `agent_tasks.errors`（错误码、原因、动作、受影响账号、上游原文摘要）；
3. 任务终态为 `blocked`（需人工处理），不得记为 `completed`；
4. 结论按降级链发布：机器人身份 → 调用方身份 → 平台内可见记录（`RESULT_CARD_FALLBACK`）+ 事件深链；
5. 事件/任务详情可见结论正文、失败原因、可执行动作与受影响账号；
6. 已开启 2FA 的正常回帖路径保持不变。

## Scope

### In
- `src/kernel/account_security.py`：错误码常量、特征匹配、动作/账号文案、任务文本识别。
- `src/domains/runtime/vcs/api_client.py`：上游 400 安全策略错误结构化映射。
- `src/api/git_repo_api.py`：网关层 `_vcs_req` 同一映射（CLI 回帖路径）。
- `src/domains/runtime/engine/stall_observe.py`：阻塞分类新增 `account_security`。
- `src/domains/runtime/engine/service.py` / `direct_executor.py`：收尾改终态、errors、事件可见、降级发布。
- `src/domains/runtime/pipeline/event_pipeline.py`：降级链「机器人身份 → 调用方身份 → 平台内记录（含事件深链）」。
  说明：调用方身份一跳为 QA 复审后补充（机器人身份被账号安全策略拒绝时换用户令牌），
  属相对初版 Spec 的显式范围扩展，此处登记以免被视为 scope creep。
- 受影响账号提取：上游错误体显式给出时取真实账号；无法提取时回落「当前用于回帖的平台账号」
  （部分满足验收 3，已在任务/事件文案中标注为兜底）。
- `src/domains/insight/routes/dashboard.py`：失败任务按 `error_code` 聚合。
- `tests/runtime/test_issue_6026_account_security_blocked.py`：分类、网关、收尾、回归覆盖。

### Out
- 上游风控策略本身；
- 409 一致性守卫误判单；
- #6030 接口层结构化错误体（本单消费其契约，未就绪时以文案特征兜底）；
- 历史静默完成记录批量补偿。

## Acceptance Criteria

- [x] 未开 2FA：不重试、`errors.code=ACCOUNT_SECURITY_BLOCKED`、任务状态非 `completed`、errors 非空。
- [x] 已开 2FA/正常回帖：行为与现状一致（无新增分支命中）。
- [x] 失败详情可见结论正文 + 原因 + 动作（含受影响账号）。
- [x] 降级链：机器人身份优先；仍失败落 `RESULT_CARD_FALLBACK`（含 `event_seq`/`event_url`）。
- [x] 任务表可按错误码聚合（errors JSON + dashboard `error_code_counts`）。
- [x] 现有测试通过，新增测试覆盖上述场景。
## 行为变更登记（QA 第五轮复审要求）

- `src/kernel/token_resolver.py::_post_comment_via_provider` 返回值由「恒 True（异常才 False）」
  改为透传底层 `event_pipeline._post_result_to_issue` 的真实结果。原因：`_post_result_to_issue`
  在无仓库/无结论/场景推荐等跳过路径返回 None，旧实现把「跳过」当「送达成功」，会让降级发布链
  误以为机器人身份已发帖而不再换调用方身份。变更后：跳过 → False（继续降级），真实发帖成功 → True。
  回归：`tests/runtime/test_issue_6026_account_security_blocked.py::TestProviderPostBool`。
- 看板 `tasks.error_code_counts` 按 `agent_tasks.errors[].error_code` 聚合（验收 5）；
  回归：`tests/runtime/test_issue_6026_account_security_blocked.py::TestDashboardErrorCodeCounts`。
