# Task: Issue #7042

按依赖顺序的竖切片，每片测试先行（RED → GREEN），一个提交一个原子变更。

1. [ ] `verification.send_failure_response/detail/headers/retry_after` + `SEND_FAILURE_REASONS`
       ——契约单测（状态码 / Retry-After / reason 有界）先红。
2. [ ] `email_service.SendOutcome` 结构化发信结果（SMTP / Resend / DEV / LOG_ONLY），旧 bool 调用点不变。
3. [ ] `send_guard.SendGuard` 熔断与 in-flight 闸 + `reset()`，单测覆盖 open / half-open / 恢复 / 饱和。
4. [ ] `verification.send_code()` 接入发送闸 + 结构化失败日志。
5. [ ] `routes/settings.py` beta-apply 改走统一映射，删除两份错误码映射表。
6. [ ] `routes/grape_auth.py` 统一 5xx `Retry-After`；`auth/email_change.py` retry_after 口径。
7. [ ] `kernel/beta_apply_metrics.py` 失败原因计数器 + beta-apply 接线。
8. [ ] 新增 `tests/mgmt/test_7042_send_code_failure_contract.py`；更新 #4481 / #6292 既有断言。
9. [ ] 全量测试（`python3 -m unittest discover -s tests -p "test_*.py"`）+ 自审查 + 建 PR。