# Plan: Issue #7042

## 方案总览
把发码失败的「状态码 + detail + 响应头 + 日志字段 + 指标 reason」收敛成一份实现：`auth/verification.py`
构造，路由只做接线；下游发信结果由 `auth/email_service.py` 结构化返回；进程内熔断与并发闸落在
`auth/send_guard.py`，由 `verification.send_code()` 在真正调用下游前后占用。

## 改动
1. **`auth/verification.py`（唯一失败契约源）**
   - `SEND_FAILURE_REASONS` 有界枚举：`rate_limited` / `store_unavailable` / `upstream_unavailable` /
     `circuit_open` / `inflight_saturated`。
   - `send_failure_status()` 不变（429 / 503）；`send_failure_reason()` 先采信 verdict 显式 `reason`
     （熔断 / 并发闸置位），再按 error_code 归类。
   - 新增 `send_failure_retry_after()` / `send_failure_detail()` / `send_failure_headers()` /
     `send_failure_response()`：5xx 默认 `Retry-After=30`（verdict 优先），429 只透传 verdict 的
     `retry_after`。
   - `send_code()` 在限流判定之后、调用下游之前占用发送闸；熔断 / 并发超限直接返回
     `CODE_SEND_FAILED` + `reason`；发信失败日志改结构化（scene / error_code / reason / provider /
     downstream_status / exception），不打印响应原文与邮箱。
2. **`auth/email_service.py`（结构化发信结果）**
   - 新增 `SendOutcome(ok, provider, downstream_status, error_type)`，`__bool__` 返回 `ok`，旧
     `if not result` 调用点行为不变。
   - SMTP 失败取 `SMTPResponseException.smtp_code` 与异常类名；Resend 非 2xx 记 HTTP 状态；
     成功 / DEV / LOG_ONLY 路径填 provider。
3. **`auth/send_guard.py`（新增，进程内）**
   - `SendGuard(failure_threshold, cooldown_seconds, max_inflight)`：`acquire()` 返回空串放行或
     `circuit_open` / `inflight_saturated`；`release(ok)` 结算并发槽并推进熔断状态机
     （closed → open 阈值 → cooldown 后半开单探测 → 成功关闭 / 失败重开）；`reset()` 供测试隔离。
4. **`routes/settings.py`**：删除 `_SERVER_FAULT_ERROR_CODES` / `_RATE_LIMIT_ERROR_CODES`，
   `_verification_failure()` 改调 `send_failure_response()`；失败时记
   `record_send_code_failure(reason)`。
5. **`routes/grape_auth.py`**：`_raise_send_code_failure()` 用统一 `(status, detail, headers)`；
   新增 `_email_change_http_error()`，5xx 带 `Retry-After`，两处 change-email 捕获点改用它。
6. **`auth/email_change.py`**：发码失败时 `retry_after` 取 `send_failure_retry_after()`，让路由层
   能出 5xx 的 `Retry-After`。
7. **`kernel/beta_apply_metrics.py`**：新增 `grape_beta_apply_send_code_failure_total{reason}` 与
   `record_send_code_failure(reason)`，reason 取 `SEND_FAILURE_REASONS`。

## 测试 seam
- 契约层 seam：`verification.send_failure_response()`（纯函数），以及 HTTP 层通过
  `client.post(...)` 观察 status / detail / `Retry-After`。
- 熔断 seam：`verification.send_code()`（公开行为 = 返回 verdict + 下游 mock 调用次数），
  时钟经 `send_guard._now()` 注入。
- 日志 seam：`caplog` 断言 `verification` logger 的 WARNING 文本字段。

## 测试
新增 `tests/mgmt/test_7042_send_code_failure_contract.py`：
- 同 verdict 在 beta-apply 与 auth 各入口状态码一致 + 5xx 带 `Retry-After`（默认 30 / verdict 优先）。
- 失败日志字段齐全、不含 provider 响应原文与邮箱。
- 熔断打开后下游 mock 调用计数为 0；cooldown 后半开单探测；成功关闭、失败重开；in-flight 超限快速失败。
- `email_configured=False` 与正常发码回归不变；失败原因指标 `{reason}` 可查询。

## 既有用例更新
`tests/mgmt/test_issue_4481_beta_apply_email.py`：502 断言改为 503 + `Retry-After`，指标用例补失败原因维度；
`test_issue_6292_send_code_distinction.py` 的分流口径不变（5xx `Retry-After` 由新用例覆盖，避免同义重复）。