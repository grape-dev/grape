# Plan: Issue #6873 — worktree 分支名对齐 PR head ref

## 方案概述
「物化即同名」为主、卡片核对为辅。PR head 模式（`_pr_head_mode`）下把工位本地
分支名覆盖为 PR head ref；会话隔离改由 PR 维度独立 worktree 目录承担，不再靠
分支名区分。派发卡片携带 `pr_head_ref`，Agent 侧据此核对本地分支并在必要时
按 `HEAD:<ref>` 推送。

## 落点与改动
| 模块 | 改动 |
|------|------|
| `src/domains/runtime/engine/repogit.py` | `_ensure_issue_worktree_impl` 在 `_pr_head_mode` 且解析到 head ref 时，把 `branch` 覆盖为 head ref（去掉 `refs/heads/` 前缀；排除基线/HEAD/detached 无效输入）；`remove_issue_worktree_if_pushed` 按工位真实分支核对推送状态。 |
| `src/domains/runtime/engine/a2a_sha_authority.py` | 派发字段新增 `pr_head_ref`（= `delivery_ref`），sha echo 透出。 |
| `src/api/a2a_dispatch.py` | 派发 env 注入 `GRAPE_PR_HEAD_REF`。 |
| `src/kernel/prompt_builder.py` | coding 承接 PR 优化时渲染 PR head ref 一致性锚点与 push 兜底指引。 |

## 关键决策
- **隔离交给目录**：PR 维度 worktree 路径 `issues/<n>/pr-<p>/<agent>` 已隔离，
  分支名可安全对齐 head ref；同 Issue 主工位在交付后已被回收，不与之争抢。
- **无效输入保护**：head ref 为空 / `HEAD` / `detached` / 等于基线时不覆盖，
  避免把共享基线 checkout 进工位后 reset 移动基线 ref。
- **复用迁移**：旧派生分支工位在新一轮判定为 `wrong_branch`，走既有
  `refuse_reuse`（先存档再移除重建），不丢未推送提交。

## 测试
- `tests/runtime/test_issue_6038_coding_pr_head_worktree.py`：分支同名化 + 直推回写
  PR head 且不产生游离分支 + 派发卡片字段。
- `tests/runtime/test_issue_5241_pr_head_checkout.py`：PR head 检出模式分支 tracking。
- `tests/runtime/test_repogit.py::TestPrScopedWorktree`、`test_issue_5139`：
  非 PR head 模式派生分支行为不变。

## 风险
| 风险 | 缓解 |
|------|------|
| 旧派生分支脚本依赖 | 仅在 PR head 模式改名；目录不变，回收按真实分支判定 |
| head ref 与基线同名异常输入 | 显式排除，保持派生名 |
| CLI 侧 refspec 兜底未在本仓 | 分支同名化使正常场景无需兜底；CLI 兜底列入 grape-cli 配套变更 |