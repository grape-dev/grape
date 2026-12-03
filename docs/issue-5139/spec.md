# Spec: Issue #5139 — qa 工作区远端分支交付状态校验

## 目标
qa（inspector）工作区初始化时以远端真实状态为准：远端 `feat/issue-N` 不存在时，
不创建同名本地占位分支冒充「已交付」，改为检出基线分支并显式暴露 `branch_delivered=false`。

## 范围
- `repogit.ensure_issue_worktree`（direct/worker 共用唯一入口）：建树前探测远端交付分支。
- 仅权威远端分支列表确认不存在（等价 `grape git-repo commits --sha feat/issue-N` 返回 404）
  视为未交付；网络失败/分页截断（None）保持原流程，不误判。
- 远端缺失：detached 检出 `$WORK_BRANCH` 基线，工作区元数据
  `.grape-workspace.json` 落 `branch_delivered=false` + 提示文案。
- `repogit._build_qa_delivery_env`（direct/worker 共用装配）：追加
  `GRAPE_BRANCH_DELIVERED=false` / `GRAPE_BRANCH_DELIVERED_HINT`，正常交付仍保持四键契约。
- qa-cli runbook 补充「远端 404 = coding 未交付」判定口径与可复现验证步骤。
- coding 自身分支尚待推送，不做该探测，行为不变。

## 非目标
- coding 推送流程改造；推送失败通知；基线只读降级（#2245 既有口径）。

## 验收标准
- [x] 远端目标分支缺失时 qa 工作区检出基线，不创建本地 `feat/issue-N` 占位分支。
- [x] 探测口径为 coding 交付分支 `feat/issue-N`；PR 维度（`pr_number` 有值、工位
      `.../pr-P/qa`）同样探测 `feat/issue-N`，不因 `feat/issue-N-pr-P` 远端 404 误判未交付。
- [x] 环境变量/工作区元数据可机读 `branch_delivered=false` 与提示文案；状态与环境
      优先级：已按被审 PR head sha 对齐时以对齐结果为准，不再同时出现 false 与有效
      `GRAPE_DELIVERY_SHA`。
- [x] 网络不可核实（None）时保持原流程，不误判未交付。
- [x] qa runbook 明确远端 404 = coding 未交付，并给出 `commits --sha` / `ls-remote` 复核步骤。
- [x] 远端缺失时**复用工位**同样强制检出基线（不因复用在旧交付 sha 上停留），marker 宣称的
      「已改检出基线」与真实 HEAD 一致；PR 维度 `pulls get` 抖动（`pr_query_failed`）走同一机制。
- [x] marker `branch_delivered=true` 仅表示「远端交付分支存在」，不表示已按被审 head 对齐：
      元数据另落 `branch_delivered_aligned` / `branch_delivered_head_check`，`degraded_unverified`
      时消费侧须先重取 `pulls get` 再判定（qa runbook 优先级同口径）。
- [x] 新增 tests/runtime 覆盖（含 PR 维度探测、状态自相矛盾、复用强制基线检出、
      head 未核验不标已对齐）；`test_repogit` / `test_issue_3482_workspace_order` /
      `test_issue_2245_git_writable` 回归通过。