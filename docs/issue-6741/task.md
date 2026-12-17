# Task: Issue #6741

- [x] `transient_retry.py`：断连判据对账现场载荷（`data.details` 按内容判）+ session_id 脱敏入口
- [x] `transient_retry.py`：裸 `gateway` 容器键收窄为「内容带签名」，只有 `gateway*` 专用键按键名认定
- [x] `hermes_acp.py`：断连原因只取散文键、不整段 dump `data`（不把 `gateway_session_id` 等私有 id 写进原因）
- [x] `transient_retry.py` / `hermes_acp.py` / `acp_client.py`：拍平文案递归剔除网关私有键，
      `failure_info.message` 与任务 `errors` 不带原始 id；断连日志改用已掩码 id
- [x] `hermes_acp.py`：`_resume_gateway_turn` 只做一次查询，结果记 `resume_failed` / `undetermined`
- [x] `hermes_acp.py`：`stream_execute` / `_run_acp_session` 共用 `_gateway_disconnect_outcome` 接线
- [x] `hermes_acp.py`：探测超时 env 可配并按任务剩余预算收敛；归因文本上限复用 `MAX_MESSAGE`
- [x] `failure_info.py`：`gateway_name` / `disconnect_reason` / `session_id` / `resume_outcome` 读写与补偿透传
- [x] `failure_info.py`：网关归因只认 `gateway_disconnected` 帧（`session_id` 非网关专属键）
- [x] `failure_info.py`：`_mask_session_id` 披露口径收敛为具名常量（可见位数不随 id 长度增长、
      隐藏段不短于可见段），披露位数取 `<undecided>` 占位、未定期间整串隐藏，补边界用例
- [x] `hermes_acp.py`：`session/resume` 失败原因先经会话 id 掩码再 `redact_text`（原因进日志
      与告警文案，是 `session_id` 字段掩码之外的并列通道）
- [x] `transient_retry.py`：`gateway_disconnected` 分类独立、不进自动重派（避免重发可能已完成的工作）
- [x] 回归测试：现场载荷判据 / 不重发 prompt / 完成态不宣称 / 不重派 / 归因落库 / 本地路径一致
- [x] 现有相关测试通过（`test_issue_3433_failure_info`、`test_issue_6187_probe_session_reuse`、
      `test_hermes_stderr_tail_and_init_retry` 与本单套件共 75 passed）
- [ ] 完成态判定：待 hermes/openGW `session/resume` 真实响应样本（完成/中断各一份）
