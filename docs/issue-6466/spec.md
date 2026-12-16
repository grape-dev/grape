# Spec: Issue #6466 — dzg 流程平台层问题集（8 项实证）

> 来源：用户反馈后台 id 29911（Lingxi-HandsOn/gallery #870/#879/#887/#899，event seq 199797–201735）。
> 目标基线：`weekly-mys`。

## Objective

平台服务端在「外部事件接入 → 需求卡阶段/状态流转 → 派发 → 执行/探针 → 结果写回 → 终态」链路上逐项消除 8 类实证阻断，使无人值守链路不再依赖人工兜底。

## Scope

| 项 | 期望行为 | 落点 |
|----|---------|------|
| S1 评论语义路由 | `issue_comment`/PR 评论按内容语义分流（需求→issue / 缺陷→qa / 环境→sre），阶段仅作兜底 | `src/domains/runtime/pipeline/comment_semantic_routing.py` + `event_pipeline._resolve_issue_stage_agent` |
| S2 复审自动退回 | QA 复审 `needs_changes` 含格式类 Required 时允许自动退回 coding，不被终态守卫折叠 | `src/api/review_format_gate.py` + `a2a_terminal_guard.guard_terminal_dispatch` |
| S3 派发三态 | 认领后中断必有终态；绑定节点波动不溢出全局池 | 既有 `a2a_dispatch`/`scene_targets`/`takeover_window`（基线已具备） |
| S4 停摆检测 | 子进程活跃（npm install 等）期间不判停摆；真实无进展仍判死 | `src/domains/runtime/engine/child_activity.py` + `scheduler._sweep_no_progress_tasks` |
| S5 事件终态单源 | 真实 completed 不被重派/停摆标记覆盖，写回幂等 | 既有 `event_store.update_event_status` 终态幂等（基线已具备） |
| S6 baseline guard | 评论触发重跑前对残留 worktree 清理或快进 | 既有 `repogit._validate_issue_baseline` 自愈（基线已具备） |
| S7 格式门禁 | 仅格式类 Required 时链路不中断，功能/断言失败仍拦截 | `src/api/review_format_gate.py` + `qa_gate._classify_qa_text` |
| S8 awaiting-user | issue 可进入/退出等待位，等待期间不派发下游 | 既有 `issue.status=awaiting_input` 双态（基线已具备） |

## Acceptance Criteria

- [x] S1：活跃阶段 Issue 的评论按语义分流（需求→issue / 缺陷→qa / 环境→sre）；
      `done` 与 `pending_review` 显式不改派——`done` 已终态，`pending_review` 由
      审核点 owner（哨兵 owner 保持不分发）收口复审，避免把评论硬派给已终态节点。
- [x] S2：格式类 Required 的复审 A2A 不被 needing-human 终态折叠。
- [x] S3/S5/S6/S8：基线既有实现覆盖，回归用例保持全绿。
- [x] S4：子进程活跃时跳过本轮停摆回炉；无子进程活动时语义不变。
- [x] S7：仅格式类 Required 的 QA 结论判 pass（等价 Consider 放行）；含功能/断言失败仍判 fail。
- [x] 新增用例覆盖 S1/S2/S4/S7，现有测试全绿。

## Out of Scope

- 技能层自愈与五节点运行卡（已闭环）。
- 前端页面呈现改造。