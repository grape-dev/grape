# Plan: Issue #5286 — inspector 基线 ref 刷新

## 设计决策
| 决策 | 选项 | 选择 | 理由 |
|---|---|---|---|
| inspector 是否刷新基线 ref | 跳过 / 仅刷新 ref | 仅刷新 ref | 不破坏 HEAD=交付 sha 语义，同时消除过期 ref |
| 基线对比基准 | 本地 `<base>` / `origin/<base>` | `origin/<base>` | 远端权威，天然规避本地 ref 过期 |
| 本地基线 ref 被别处检出时 | 强制改写 / 跳过并告警 | 跳过本地、只刷 origin 并告警 | 改写会让其它 worktree 的 HEAD 分支指针变化 |

## 改动点
1. `src/domains/runtime/engine/repogit.py`
   - 新增 `_refresh_baseline_ref(issue_dir, expected, ...)`：`git fetch origin <expected>`
     后 `update-ref refs/heads/<expected> origin/<expected>`；不移动 HEAD、不做 ff；
     fetch 失败（只读/离线）仅告警沿用已有 refs；本地分支被其它 worktree 检出时只刷
     origin ref 并告警。
   - `_validate_issue_baseline`：inspector 分支由「直接 return」改为先 `_refresh_baseline_ref`
     再 return（仍不进入分支基线闸门）。
   - `ensure_issue_worktree`：`_align_inspector_delivery` 检出被审 PR head 后显式调用
     `_refresh_baseline_ref`，保证基线 ref 最新。
2. `.grape/skills/qa/code-quality/qa-cli/references/qa-runbook.md`
   - Step A1：解析 `$WORK_BRANCH` 后增加本地/远端基线 ref 比对，落后则 `WARN baseline_ref_stale`。
   - Step A2：基线 diff 改用 `origin/$WORK_BRANCH...HEAD`（必要时先 fetch），输出
     `baseline_diff_files` 计数与 `pulls files` 的 `changed_files` 对照。
3. `tests/runtime/test_issue_5286_inspector_baseline_refresh.py`：复现场景回归。

## 风险
| 风险 | 缓解 |
|---|---|
| 刷新 ref 影响 HEAD 对齐语义 | 只 `update-ref`，不 checkout/ff，HEAD 不动 |
| 只读 gitdir fetch 失败 | 仅告警，沿用 mirror 已有 refs（#2245） |
| 本地基线被检出导致指针漂移 | 检出时跳过本地改写并告警 |