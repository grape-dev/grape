# Task — Issue #4444

- [x] T1 `service.py`：抽 `_reencrypt_env_extra_batch`（keyset 有界批、失败保留原值），迁移循环复用
- [x] T2 `service.py`：新增 `sweep_env_extra_plaintext_rows` + `_count_env_extra_plaintext_rows`，刷新存量 Gauge
- [x] T3 `insight/observability`：新增 `grape_env_extra_plaintext_rows_remaining` Gauge + setter
- [x] T4 `scheduler.py`：每 3600s 到期检查 + 分布式锁执行 sweep
- [x] T5 `deploy/alerts.yml`：新增 `GrapeEnvExtraPlaintextRows`
- [x] T6 `env_extra_security.py`：告警节流按行 id 去重、附 agent 归属
- [x] T7 `service.py`：`get_task`/`sync_task_session_token` 调用 `decrypt_env_extra` 传 agent_type
- [x] T8 用例：`tests/runtime/test_issue_4444_env_extra_cycle.py`
- [x] T9 回归：`tests/runtime/test_issue_3770_env_extra_plaintext.py` + `make lint` + `scripts/check-arch.py`
- [x] T10 文档：`docs/issue-4444/{spec,plan,task}.md` + Issue 评论