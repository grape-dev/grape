# Plan: Issue #6026

## 设计

### 1. 错误分类（kernel 单一事实源）
新增 `src/kernel/account_security.py`：
- `ACCOUNT_SECURITY_BLOCKED` / `RETRYABLE=False` / `ACTION_TEXT`；
- `is_account_security_blocked(status_code, text)`：4xx + 安全策略特征（安全评级/两步验证/2FA/第三方绑定/邮箱未验证）命中；
  无状态码（runtime 自由文本）时额外要求失败上下文，避免「已开启 2FA」误判；
- `build_error_detail()` / `build_task_error()` / `detect_in_task_text()`：统一原因、动作、账号、原文摘要。

### 2. VCS 适配层
- `VcsApiClient._do_request`：HTTPError → 命中特征覆盖 `error_code` 并增补 `retryable/action/account`；
- `git_repo_api._vcs_req`：上游 `UpstreamAPIError` 命中特征时覆盖 4xx detail（CLI 回帖路径同源）。

### 3. Runtime 收尾
- `complete_task`：识别 result_text/errors 中的账号安全拦截 → `exit_code=1`、任务终态 `blocked`、
  errors 落结构化条目、事件 result 前缀「原因｜事件 seq｜结论」，failure_info 带 `error_code`；
- `direct_executor` 同口径（direct/worker 双路径不分叉）；
- 降级发布：优先机器人身份；失败时 `_post_result_to_issue` 落 `RESULT_CARD_FALLBACK`（结论 + 原因 +
  `event_seq` / `event_url`），事件详情始终可见结论。

### 4. 可观测
- `stall_observe.classify_blocking_error` 新增 `account_security` 阻塞类；
- dashboard `tasks.error_code_counts` 按错误码聚合；
- i18n `ACCOUNT_SECURITY_BLOCKED` 文案（zh/en）。

## 风险与回退
- 特征误判：仅 4xx + 强特征；成功文案不命中；不改变普通 400 语义。
- 降级重复评论：仅主身份被账号安全拦截时换身份；其它错误保持原语义。
- 新终态：复用既有 `blocked`（人工修复闸），事件侧仍按 `failed` 归档，不改事件状态域。