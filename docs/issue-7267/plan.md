# Plan: Issue #7267

## 改动点

`src/domains/runtime/pipeline/event_pipeline.py`

1. 新增 `_structured_pr_issue_refs`：读结构化关联
   （`inner_issue_nums`、关系形态的 `close_related_issue`、`closing_issues` /
   `closes_issues` / `linked_issues`、源分支 `issue-N`），取并集，不读正文/标题；
   同号结构化关联保留。
2. 新增 `_sole_structured_pr_issue`：唯一命中返回编号，多候选返回空串（fail-closed），
   无结构化关联返回 `None` 以继续既有回退链；通过 `reason_out` 回传
   `multiple_candidates`，供派发日志区分「无关联」与「多候选」。
3. `resolve_pr_issue_id` 在标题/正文之前先走结构化关联；PR 详情 API 同样先读
   结构化字段，再走 head.ref / 标题显式关联（声明式关键字与 `/issues/N`）/ 声明式
   正文 / 关联端点（Issue #7145：标题裸 `#N` 不作回退）。`inner_issue_nums`
   会被创建侧从正文 `#N` 自动登记，因此与源分支冲突时按并集 fail-closed，不短路。
4. `run_pipeline`：`pull_request_opened` 解析不到结构化关联时输出
   `reason=missing_related_issue` 降级日志，PR 审查仍按 PR 维度继续。
5. `_mark_pr_issue_unlinked`：任务环境追加 `ISSUE_LINK_MISSING_REASON=missing_related_issue`。

## 风险

- 平台结构化关联缺失的 PR 依赖源分支/标题显式关联/声明式回退，与 #680/#7145/#6944 口径一致。
- 结构化关联多候选时不再猜测，改为 fail-closed 并留 WARNING，可回捞。
- 正文任意 `#N` 仍保留在解析链之外，只有 `fixes/closes/关联/修复/关闭 #N` 进入回退。

## 测试

- `tests/runtime/test_issue_7267_pr_opened_structured_link.py`：正文无关编号不绑定、
  结构化关联优先、多候选 fail-closed、详情结构化兜底、同号不串号、声明式回退、
  降级环境标注。
- 回归 `test_event_pipeline_pr_issue` / `test_issue_6944` / `test_issue_252` /
  `test_issue_6615` / `test_issue_5468` 等既有用例。