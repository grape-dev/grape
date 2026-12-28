# 实现方案（Issue #8029）

1. `src/kernel/agent_roles.py` 新增 `REMEDIATION_ROLE = ROLE_GENERATOR`。
2. `event_pipeline`：阶段矩阵值经 `to_role` 转为角色，读取侧归一 owner/agent，出边界 `role_to_legacy` 回旧名；发布直通 `sre` 判定改用 `RELEASE_EVIDENCE`；附件消费改用 `CONTEXT_CONSUMERS`。
3. `org_dispatch` / `scene_precheck`：保留原 `sre`/`deploy` 词法子串路径，追加 `to_role ∈ DEPLOY_TARGET`。
4. `sre_merge_exempt`：豁免阶段集合由 `ROLE_VALIDATOR`/`ROLE_GENERATOR` 派生，比较前 `to_role(stage)`。
5. `a2a_skip_nodes`：`DEPLOY_TARGET_AGENTS` 由 `DEPLOY_TARGET` 派生，使用点改 `to_role(target) in DEPLOY_TARGET`。
6. `a2a_dispatch`：`target_node` 缺省值由 `ENTRY_ROLE` 经 `role_to_legacy` 派生，保持对外 `vod`。
7. `prompt_builder`：附件消费判定改用 `CONTEXT_CONSUMERS`。
8. `repo_credential_guard` / `mgmt.public`：写仓 Agent 判定改用 `to_role ∈ REPO_WRITERS`；实际落点见矩阵文档。
9. `routing`：`issue_opened` 入口由 `ENTRY_ROLE` 派生并经 `role_to_legacy` 输出。
10. `terminal_disposition`：`resume_issue` 默认负责人由 `REMEDIATION_ROLE` 派生。
11. `task_type_routing`：必需节点值改为角色元组，消费点按 `to_role(node)` 比较，对外输出旧名。
12. 新增 `tests/runtime/test_b2_semantic_parity.py` 对照测试与 `docs/issue-8029/value-set-matrix.md`。