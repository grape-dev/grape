# Plan: Issue #6944

## 改动点

`src/domains/runtime/pipeline/event_pipeline.py`

1. `resolve_pr_issue_id` 回退链改为证据判定：
   - 分支 `issue-N` → 标题 `#N`（跳过自引用）→ 正文/commit 声明式引用（唯一）→ PR 详情 API（分支/标题/正文）→ `pr_linked_issues` 唯一命中。
   - 删除 payload `issues` 与 PR 详情 `issues` 的取最大回退；这两处只用于输出 `background_reference` WARNING。
2. `_max_issue_from_issues` 改为 `_linked_issue_candidates` + `_sole_linked_issue`：只有恰好一个候选才返回编号，多候选返回空串并输出 `multiple_candidates` WARNING。
3. `resolve_issue_id` 删除 `issues` 列表兜底，避免 PR 事件经该函数重新引入猜测。
4. `_inject_issue_pr_env`：PR 事件（含 PR 订阅伪 id / ticket）解析不到关联 Issue 时统一写 `ISSUE_NUMBER=""`、`ISSUE_NUMBER_MISSING=1`、`ISSUE_LINKED=0`，并清掉旧 `GRAPE_ISSUE_ID`；ticket 仍保留 `GRAPE_PR_TICKET_ID`。
5. 强信号命中保持 info；候选不采用输出结构化 WARNING（repo、pr_number、候选、reason）。

## 风险

- 原先靠最大编号「蒙对」的 PR 失去关联：由分支/标题/正文/平台关联端点覆盖，丢弃候选落 WARNING 便于回捞。
- 7 处调用点：入口收敛在 `resolve_pr_issue_id` / `resolve_issue_id`，逐处核对。

## 测试

- 更新 #680/#5468 中依赖「issues 最大」的断言。
- 新增无信号、单关联、多关联、仅背景引用、强信号回归、注入置空用例。