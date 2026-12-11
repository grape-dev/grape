# Plan：Issue #6521 — closed Issue + 关联 PR 可复核时放行复核类交办

## 决策
| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 放行判据 | ① 依赖 context 标记 ② 自动判定 PR 可复核 | ②（#6521）+ 保留①（#5260） | 复核对象是 PR，Issue 关闭不改变 PR 待审查事实；context 标记仍作为兜底 |
| PR「有效」定义 | ① PR 存在即可 ② 仅 open 可复核 | ② | 已合并/关闭的 PR 无复核价值；读取失败不放行，避免 VCS 抖动时误放 |
| 复核角色范围 | ① 所有 agent ② 仅 qa | ② | 仅复核类交办需要绕过；coding 等仍按原门禁 |
| Issue 回流 | ① 回流到 processing ② 保持关闭 | ② | 仅为 PR 复核派发，Issue 本身已如常收口，不翻动 |

## 实现路径
1. `a2a_dispatch_idempotency.check_associated_pr_reviewable(repo_key, pr_number, pr_reader=None)`：
   归一 PR 生命周期（open/merged/closed/unknown，merged 优先于 closed），仅 `open` 视为可复核。
   读取失败/未知 fail-closed（`reviewable=False`）。`A2A_REVIEW_AGENTS=("qa",)`。
2. `webhook.py` closed 门禁：在 #5260 显式后续语义判定之后，若未放行且 `pr_number` + 复核角色，
   调 `check_associated_pr_reviewable`；可复核则放行并落 `_closed_followup=pr_open:PR#<n>` 标记
   （供终态守卫豁免），不调用 `resume_issue_for_closed_followup`。
3. 拒绝响应：`issue_closed` 拒绝时补 `detail.associated_pr_number/associated_pr_state`，hint 说明
   「仅 PR open 时自动放行」。
4. 契约与文档同步；新增 `tests/api/test_issue_6521_closed_pr_review.py`。

## 测试
- 单元：PR 状态归一（open/opened/merged/closed/merged flag/unknown/异常/非法号）。
- 端点：PR open 放行；merged 拒绝并带状态；coding 不放行；无 pr 拒绝；仅 pr 锚点派发。
- 回归：#5260 / #6181 / #5990 / #5129 / #6141 / #5132 全绿。