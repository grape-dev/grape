# Issue #5307 — 实施计划（方案 B）

## 本仓（grape-dev/grape）改动

1. `src/api/git_repo_api.py::_deny_takeover_mutations`
   - 新增 `GOVERNANCE_ALLOWED_WRITES` / `GOVERNANCE_DENIED_WRITES` /
     `GOVERNANCE_DEGRADATION_HINT` 与 `_governance_denied_detail()`。
   - 403 文案点名 `labels/assignee/milestone_id` 与里程碑写，并给出「评论建议 +
     维护者手动落地 + `grape git-repo milestones` 只读查重」降级路径；
     响应体增补 `allowed_writes` / `denied_writes` / `degradation` 字段。
   - 行为不变：仍维持 403（方案 B）。
2. `tests/api/test_tko_governance_deny.py`
   - 新增 403 文案可执行性断言；
   - 新增 `PATCH issues`（labels/assignee、milestone_id）与 `POST milestones`
     端点级 403 用例；既有 PR/评论放行用例保持绿。
3. `docs/openapi/10-git-repos.md`
   - 新增「会话 token 写权限边界」章节；标签创建/里程碑创建端点补 403 提示；
     里程碑只读入口与降级路径写清。

## 跨仓（技能文档，需在 grape-skills / grape-cli 单独提 PR）

> 技能文档由独立仓供给，不能在本 PR 内改动；以下为必须落地的清单，避免文档与实现再次漂移。

`grape-skills`（官方部署源，`skills/issue/feedback-loop/issue-cli/`）与
`grape-cli`（CLI 内置，`skills/issue-cli/`）需同步：

- `SKILL.md` 安全硬约束第 1 条：把「`tk_` 覆盖 git-repo」收窄为「`tk_` 只写
  建 PR/建 Issue/评论；Issue 元数据写与里程碑写 403」，并指向降级路径。
- `references/issue-runbook.md` Step 4：
  - 删除「必然 403」的 `issues update` 带 `labels`/`assignee` 写步骤（或改为
    「先探测 → 403 即转评论建议」，不再每次试错）；
  - 明确标签/负责人/里程碑以评论建议、维护者手动落地；
  - 速查表把 `issues update labels 403` 从「维护者权限不足」升级为「会话 token
    无此写权限 → 走降级路径」。
- `references/labeling-guide.md`：打标签流程改为「只读 `labels list` + 评论建议」，
  删除 `issues update {labels}` 的必然 403 步骤。
- `references/assignee-guide.md`：分配负责人改为评论建议 + 维护者/manual 配置，
  删除 `issues update {assignee}` 的必然 403 步骤。
- `references/grape-cli-reference.md`：token 能力表写明 Issue 元数据/里程碑写需
  `grape_`/JWT；里程碑只保留 `milestones`（list）只读用法，不提供 create/update。

## 方案 A（待裁决，不作为本 PR 默认）

若平台安全 owner 裁决放行受限字段：仅放开 `issues update` 的
`labels`/`assignee`/`milestone_id` 与 `milestones create`，正文改写/close/state
仍拒绝；同时更新技能文档回写与对应测试（放行分支）。