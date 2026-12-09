# Spec — Issue #6158 任务提交绑定（commit_binding）写入与权威读回

## 目标
在平台服务端补齐「任务 ↔ 隔离工作区 ↔ 提交」的权威绑定：认领/建树后写入，
`tasks current` 与独立 GET 端点可读回，使认领—交付链从 `runtime_binding=unverified`
变为可验收。

## 范围
### In Scope
- `POST /api/tasks/commit-binding`：写 workspace_id/task_sha/head_ref/base_ref，
  `expected_old_sha` CAS，冲突返回结构化 409 `COMMIT_BINDING_CONFLICT`。
- `GET /api/tasks/commit-binding`：独立读回 task_id/workspace_id/task_sha/head_ref/base_ref。
- `tasks current --json-out`（底层 `GET /api/tasks/current`）增补 workspace_id/task_sha
  与 runtime_binding 根因/恢复路径。
- `repos workspace?task_id=` 按 task 回传隔离工作区与绑定读回。
- 数据模型 `grape_t_task_commit_bindings` + 注册迁移 `202612080002`。
- Worker（agent.py）与 direct（direct_executor.py）认领建树后写绑定。

### Out of Scope
- 应用仓库 `forest-debate-club` 侧改动。
- QA/SRE 既有 2889/2890/2891 流程行为重设计。
- QA/SRE **应用侧流程**（从 PR 源仓库/分支取完整 SHA、PR 正文陈旧且更新 403 的处理、
  评论证据读回）：本 PR 只提供其所需的权威读回字段（task_sha/head_ref/base_ref）与
  `commit_on_ref` 校验原语，流程接线由 QA/SRE Agent 后续 Issue 承接并保留追踪项（见 T9/T10）。

## 语义
- `expected_old_sha=None`（内部认领写入）：无 CAS 刷新。
- `expected_old_sha=""`：仅首写。
- `expected_old_sha=<sha>`：必须等于当前 task_sha，否则冲突且回报 `current_task_sha`。
- unverified 根因：`commit_binding_missing` / `workspace_id_missing` /
  `workspace_path_absent` / `task_sha_missing`，均附恢复路径，不静默返回 null。

## 验收
- CAS 冲突结构化错误码；GET 独立读回五字段。
- tasks current 返回 workspace_id + task_sha，repos workspace 可按 task 定位。
- 边界：工作区与记录同时落后（workspace_path_absent）、合并前 head 前进（CAS 更新）、
  本地未提交变更不伪造新 sha、其他工作区保护（跨 task expected_old_sha fail-closed）。
- 既有测试通过；新增测试覆盖新功能。

## 复审补强（QA 两轴）
- CAS 原子性：`UPDATE ... WHERE task_id=? AND task_sha=?` 条件更新 + 微秒时间戳回读校验，
  不依赖 MySQL 同值 UPDATE 的 rowcount；冲突回报的 current_task_sha 取自回滚后重读的最新值。
- 读失败区分：`read_commit_binding` 在 DB/连接故障时抛 `CommitBindingReadError`，
  不再伪装成「绑定不存在」；tasks current 落 `commit_binding_read_error` 根因，GET 返 503。
- 唯一键冲突精确分类：INSERT 仅把唯一键/主键冲突归一为 409，其余 DB 故障原样上抛。
- GET 路由透传 repo_key/issue_id/agent_type，派生工作区回退与 tasks current 同口径。
- SRE merged_sha 校验：`commit_on_ref(workspace_dir, sha, ref)` 以
  `git merge-base --is-ancestor` 判定合并提交是否位于目标分支；无法判定即 False（fail-closed），
  覆盖目标分支前进、分叉提交与对象不可达。
  - **流程接入状态（延期项）**：本 PR 只交付校验原语与测试，**尚未接入任何 SRE 流程**
    （仓内当前无 `merged_sha` 消费点；`branch_guard._ancestor_relation` 仅服务 push 漂移判定，
    与验收语义不同，保留各自实现）。SRE 合入记录 → `merged_sha` → 目标分支归属校验的接线
    归 SRE Agent/后续 Issue 承接，验收时以此条为追踪项。
- 首写 CAS 原子性补强（QA 复审）：并发首写（`expected_old_sha=""`）败者一律报
  `concurrent_insert` 冲突，仅在 `expected_old_sha=None`（认领刷新）时允许无条件更新；
  行已存在时 `expected_old_sha=""` 报 `binding_already_exists`，不再命中
  `WHERE task_sha=""` 覆盖（即便当前 `task_sha` 为空串）。
