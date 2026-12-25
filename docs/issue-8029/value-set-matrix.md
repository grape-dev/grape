# 值域矩阵（Issue #8029 / M1-B2）

基线：`dev @ d9f9a9c7442b2de6b54f15c074801f3edc0822f2`
内核唯一来源：`src/kernel/agent_roles.py`
B2 新增：`REMEDIATION_ROLE = ROLE_GENERATOR`

## 13 处语义特判角色化

| # | 语义特判 | 落点 | 判定口径 | 状态 |
|---|----------|------|----------|------|
| 1 | 阶段矩阵 | `src/domains/runtime/pipeline/event_pipeline.py` `_STAGE_EVENT_AGENT_MAP` | 值直接使用角色符号常量；读取侧经 `to_role` 归一 owner/agent；出边界 `role_to_legacy` | ✓ 已角色化 |
| 2 | 词法子串匹配 | `src/domains/mgmt/org_dispatch.py` `_is_sre_node` | 保留 `sre`/`deploy` 子串路径 + 追加 `to_role ∈ DEPLOY_TARGET` | ✓ 已角色化（追加式） |
| 3 | 合并豁免阶段 | `src/domains/runtime/sre_merge_exempt.py` | 角色集合 `{ROLE_VALIDATOR}` 与阶段集合 `{"pending_review"}` 分开；比较前 `to_role(stage)` | ✓ 已角色化 |
| 4 | 发布直通 | `src/domains/runtime/pipeline/event_pipeline.py` `state.agent_type` 判定 | `to_role(state.agent_type) == RELEASE_EVIDENCE` | ✓ 已角色化 |
| 5 | 跳步白名单 | `src/api/a2a_skip_nodes.py` `DEPLOY_TARGET_AGENTS`；`src/domains/runtime/a2a_dispatch.py` 使用点 | 常量由 `DEPLOY_TARGET` 派生保持 `("sre",)`；判定 `to_role(target) in DEPLOY_TARGET` | ✓ 已角色化 |
| 6 | target_node 缺省 | `src/domains/runtime/a2a_dispatch.py` `_DEFAULT_TARGET_NODE` | `role_to_legacy(ENTRY_ROLE)`，对外保持 `vod` | ✓ 已角色化 |
| 7 | 附件消费 | `event_pipeline.py` 直接任务附件门控；`src/kernel/prompt_builder.py` 两处 | `to_role(agent_type) not in CONTEXT_CONSUMERS` | ✓ 已角色化 |
| 8 | 写仓校验 | `src/domains/mgmt/user/repo_credential_guard.py` `is_write_repo_agent`；`src/domains/mgmt/public/__init__.py` 门面 | `to_role(agent) in REPO_WRITERS` | ✓ 已角色化（落点已定位，非缺失） |
| 9 | review 归属 | `event_pipeline.py` `_resolve_issue_stage_agent` | `to_role(_owner) in REVIEW_OWNERS` | ✓ 已角色化 |
| 10 | issue_opened 入口 | `src/api/routing.py` `get_domain_agent` / `get_agent_skill_map` | 由 `ENTRY_ROLE` 经 `role_to_legacy` 输出 `vod` | ✓ 已角色化 |
| 11 | org 终节点 ∈ 部署目标 | `src/domains/runtime/scene_precheck.py` 终节点放行 | 共用 `agent_roles.is_deploy_target_node`（保留原 `sre`/`deploy` 子串路径 + 追加 `to_role ∈ DEPLOY_TARGET`）；`_sre_keys` 保持旧名集合 | ✓ 已角色化（追加式） |
| 12 | 返工缺省 | `src/api/terminal_disposition.py` `resume_issue` | `owner_agent` 默认值由 `REMEDIATION_ROLE` 经 `role_to_legacy` 落 `coding`；`stage` 保持 `coding` | ✓ 已角色化 |
| 13 | 任务类型必需节点 | `src/domains/runtime/task_type_routing.py` | 值改角色元组；消费点 `to_role(node)` 比较；对外回写旧名 | ✓ 已角色化 |

## 红线保留项

| 类别 | 说明 | 状态 |
|------|------|------|
| D 类 SQL 字面量 | `agent_type='sre'` 等 SQL 字面量未改 | 保留 |
| E 类值格式 | stage 名、`vod:` 前缀、工作区目录、令牌、对外返回值格式未改 | 保留 |
| C 类展示层 | registry/locales/前端/展示文案未改 | 保留 |

## 别名扩大差异（预期）

- #7/#9/#8 等判定经 `to_role` 归一后，`sync`/`plan`/`code`/`deploy`/`release`/`test` 等已知别名纳入对应属性集合判定。
- 旧五角色名命中集合逐成员保持一致；未知值（`chat`/`auto`/`org`/`iac-sre`/`deploy-ops` 中的复合 id 本身）按透传或追加路径处理。

## 待 B2 说明（本 PR 未纳入）

- `dependency_check._WORKSPACE_GIT_AGENTS`
- `skill_materialize.CLI_REFERENCE_ROLES`
- `scene_env_detect.valid_agents`

以上 3 处枚举与 `chat`/`auto`/`org`/`done`/`all` 成员取舍属值域决策，另行开单；本 PR 不改。