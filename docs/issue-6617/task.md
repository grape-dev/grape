# Tasks: Issue #6617

- [x] `event_store.normalize_task_event_seq` 复用 live 域校验。
- [x] `agent_tasks` 增加 `sandbox_local_seq` / `seq_domain_mismatch`（DDL + 迁移）。
- [x] `enqueue_task` / direct / 失败快照对沙箱托管运行时做 event_seq 域归一与审计留痕。
- [x] `get_event_detail` 增加 task_id 反查回退与结构化 404。
- [x] 单测覆盖非 live 拒绝、live 放行、autopilot 豁免、detail 回退。
- [ ] 自审查 + 敏感信息增量扫描。
- [ ] 创建 PR 并通知 QA。