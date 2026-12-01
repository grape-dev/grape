# Plan: Issue #5241 — PR 优化场景 worktree 预置检出对齐 PR head

## 方案

在 `repogit.ensure_issue_worktree` 新增「PR head 检出模式」，仅对作者类
（非 inspector）、带 `pr_number`、且 `strict_delivery=True`（主仓被审 PR）的工位生效：

1. **解析 PR head**：优先用派发侧注入的 `delivery_sha` / `delivery_ref`
   （`GRAPE_REVIEW_HEAD_SHA` / `GRAPE_REVIEW_HEAD_REF`）；缺失时用
   `resolve_pr_head_from_api` 从 `pulls get` 补取。
2. **确保提交可用**：`ensure_delivery_commit` 按 sha → ref → `refs/pull/<n>/head`
   fetch；失败则显式降级（记 `pr_head_unreachable`）。
3. **建分支/检出**：`feat/issue-N-pr-P` 基于 PR head sha 创建；分支 ref 已存在时先
   落 `refs/grape-preserved/` 再对齐，避免丢未推送提交。
4. **tracking**：`git branch --set-upstream-to origin/<PR head ref>`。
5. **跳过基线闸门**：PR head 基准不是 `origin/<基线>`，跳过
   `precheck_baseline_alignment` / `_validate_issue_baseline`，避免把 PR head
   rebase 回基线。
6. **元数据**：`_write_workspace_marker` 落 `pr_head_available/ref/sha/head_check/hint`；
   `read_workspace_pr_head` 供执行侧补进任务 env。
7. **降级**：PR head 解析/拉取失败时从基线建树，标记
   `degraded_unresolved` + `pr_head_hint`，日志显式告警，不静默。

## 影响文件

- `src/domains/runtime/engine/repogit.py`：核心建树/标记/读取逻辑。
- `src/domains/runtime/engine/agent.py`：worker 传入 PR head / 回填 env。
- `src/domains/runtime/engine/direct_executor.py`：direct 传入 PR head / 回填 env。
- `src/domains/runtime/engine/scheduler.py`：重排预检传入 PR head。

## 测试

`tests/runtime/test_issue_5241_pr_head_checkout.py`：

- PR head 检出（HEAD == head sha、可读 PR 变更文件）
- `-pr-N` 分支基准 + tracking `origin/<PR head ref>`
- 标记元数据记录
- 复用对齐到最新 PR head
- PR head 解析失败 / 拉取失败的显式降级告警
- 非 PR 工作流回归不变

## 兼容/风险

- 关联仓 `strict_delivery=False` 不进入 PR head 模式（Issue #4842 R3）。
- QA 走既有 delivery sha 链路，行为不变。
- PR head 抖动失败 → 显式降级，不静默用基线冒充。