# Task: Issue #3878 — 实施拆解（红/绿切片）

> 主仓提交在 `feat/issue-3878`（base `arch-weekly-11-ljt`）；关联仓 grape-admin 同分支名（base `main`）。

## S1 · 客户端终态助手（agent.py）

- [ ] 绿：常量 `RUNTIME_CREDENTIAL_INVALID` + `_credential_state_path` /
      `_note_credential_invalid`（幂等）/ `_credential_terminal_state_for` / `_clear_credential_terminal`。
- [ ] 红：`tests/runtime/test_issue_3878_credential_reregister_stop.py`
      - `test_terminal_state_write_and_idempotent`
      - `test_terminal_state_not_matching_other_token`

## S2 · `_reregister_cycle` 状态码分流

- [ ] 红：`test_reregister_cycle_401_marks_terminal_and_raises`、
      `test_reregister_cycle_403_marks_terminal_and_raises`（Fake client + `last_http_error`）、
      `test_reregister_cycle_network_error_keeps_backoff`（status=0 不落终态、不上抛）、
      `test_reregister_cycle_5xx_exhausted_keeps_backoff`。
- [ ] 绿：`_reregister_cycle` try/except + `last_http_error` 分流；claim 循环 401 不再被兜底 except 吞掉
      （`test_claim_401_sets_event_and_stops_round`）。

## S3 · 启动闸门 + 注册自愈

- [ ] 红：`test_startup_guard_blocks_matching_token`（`main()` 前置 seam：`_startup_credential_guard`）、
      `test_register_success_clears_terminal`。
- [ ] 绿：`main()` 读 token 后接闸门；`_amain` 注册成功清终态。

## S4 · 服务端拒绝可观测（routes/runtime.py）

- [ ] 红：`tests/runtime/test_issue_3878_credential_reject_observability.py`
      - `test_reject_log_carries_locating_fields`（hash8/ua/device_name/engines；revoked 候选诊断 + candidate_engines）
      - `test_reject_unknown_token_diag`
      - `test_burst_alarm_fires_once_per_window`（阈值内一条 ERROR，未达阈值零条）
      - `test_reject_counter_incremented`
- [ ] 绿：`_log_credential_rejected` + `_record_credential_rejection` + 惰性 Prometheus 接线；
      `deploy/alerts.yml` 增 `GrapeRuntimeCredentialRejected`。

## S5 · 控制台（grape-admin）

- [ ] 红：`HealthServiceTest` 增 3 参派生用例；`RuntimeCredentialReissueTest`（仅 revoked 可重签/继承字段/token 格式）；
      `RuntimeDeviceService` CASE SQL 源级断言；`frontend/tests/engine-credential-invalid.test.mjs`。
- [ ] 绿：后端派生/清理护栏/重签接口 + 前端徽章/筛选/重签/清理。

## S6 · 回归与收尾

- [ ] 主仓门禁：`python3 -m pytest tests/runtime/test_repogit.py tests/runtime/test_issue_3482_workspace_order.py
      tests/runtime/test_issue_2245_git_writable.py -q` + 新增测试 + `make lint` + `python3 scripts/check-arch.py`
      （engine/ 下改动触发 AGENTS.md §6 看护）。
- [ ] 告警一致性看护：`tests/deploy/test_issue_3878_alerts_credential_rejected.py`（alerts.yml 分组标签 = 指标 `ip_bucket/hash_bucket/diag`、指标名 = `..._total`、annotation 只引用存在的标签、阈值/窗口 = `_cred_reject_threshold()`/`_cred_reject_window()`）。
- [ ] CI 登记：`.github/workflows/lint.yml` 末尾追加 #3878 step `"Revoked credential stop + reject observability regression (issue 3878)"`（三文件 13+25+9=47 例），基线 step 一条不动；step 名整串加引号——裸 `#` 前有空格会被 YAML 当注释、CI 面板名截断。同处把基线 #4347 step 名一并整串加引号（同一判据）。
- [ ] 指标基数看护（第四轮复审）：`test_registry_children_stay_bounded_across_window_rotation` —— 回收组合时连带 `Counter.remove()`，断言 registry child 数跨窗口轮换不增长（暴露时序集合 ≡ 组合字典）。
- [ ] 来源 IP 信任边界（第四轮复审）：`TestClientIpTrustBoundary` 5 例 —— 非受信 peer 丢弃 XFF、受信反代取最右非受信 hop、`TRUSTED_PROXY_IPS` 可配/置空即禁用。
- [ ] 关联仓：`mvn -q test`（如环境无 Java 则源级测试替代并说明）；`node frontend/tests/engine-credential-invalid.test.mjs`。
- [ ] 提交前黑名单拦截 + push 前敏感增量扫描（`origin/base...HEAD`）。
- [ ] 建 PR（主仓 base `arch-weekly-11-ljt`；grape-admin base `main`）→ Issue 评论 → A2A QA。
