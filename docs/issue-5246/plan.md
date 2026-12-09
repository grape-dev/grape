# Plan: Issue #5246

## 改动点
| 模块 | 改动 |
|---|---|
| `src/domains/runtime/routes/issues.py` | 伪 id 解析 `_parse_pr_pseudo_issue_id`；入口校验放宽；pending-review 伪 id 分支 `_set_pr_pseudo_pending_review`；status get 接受伪 id；detail 伪 id 标注/标题；列表排除载体行、PR 伪卡片读回审核点态 |
| `src/domains/runtime/issues_center.py` | `ensure_pr_subscription_card`：幂等建/复用最小载体行 |
| `src/api/pipeline_status.py` | 复用 `derive_review_status`（无 schema 变更） |
| `help/api/11-issues.md` | pending-review / status get 契约补充伪 id 口径 |

## 关键决策
- 载体走 `issue` 单表（复用 status+stage 单源读回），避免另立状态源；
- 扩展原端点接受 `#pr_`，与 runbook Step 6b 同一命令，避免两侧口径分叉；
- 无 DB schema 变更（无迁移）。

## 风险
- 数字链路回归 → 数字分支保持原实现，补回归用例；
- 重复卡片 → 列表显式排除 `pr_*` 载体行，由 PR 伪卡片统一呈现。