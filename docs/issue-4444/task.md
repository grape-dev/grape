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
- [x] T11 QA 复审 R1：`_reencrypt_env_extra_batch` 回写加原值 CAS（`AND env_extra=?`）+ rowcount 区分 healed/heal_skipped，补并发轮换用例
- [x] T12 QA 复审 R2：sweep 汇总失败行 id（≤20）进 `[4444-sweep]` 日志 + 「需人工介入」WARNING，告警描述同步
- [x] T13 QA 复审 R3：`test_issue_4444_env_extra_cycle.py` 接入 `lint.yml` / `windows-smoke.yml`（同 PR）
- [x] T14 QA 复审 Minor：节流表窗口淘汰 + LRU 上界（4096）+ 每 (host, 行类型) 聚合上限（20）；间隔常量删除 service 侧死常量；用例改全局 delta 口径、收紧恒真断言