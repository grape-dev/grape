# Plan: Issue #5139 — qa 工作区远端分支交付状态校验

## 设计决策
| 决策 | 选项 | 选择 | 理由 |
|---|---|---|---|
| 探测范围 | 全 agent / 仅 inspector | 仅 inspector（qa） | coding 的 `feat/issue-N` 尚待推送，缺失是正常起点，探测会误伤 |
| 探测判据 | VCS commits 404 / 分支列表 | 权威远端分支列表（`_classify_work_branch(authoritative=True)`） | 与 404 等价且沿用既有分页截断保护；失败返回 None 不与「不存在」混淆 |
| 探测口径 | PR 维度工位分支 / 交付分支 | 交付分支 `delivery_branch or feat/issue-N` | PR 维度工位分支是 `feat/issue-N-pr-P`，远端通常不存在，误用会把每个 PR 维度 qa 工位判未交付 |
| 缺失处理 | 检出基线 / 保留占位+标记 | detached 检出基线 + 标记 | 不造占位分支；detached 避免多 Issue 争用同一基线本地分支 |
| 状态暴露 | env / 元数据 | 两者都写 | env 供 agent 机读，元数据供跨轮/离线核对 |
| 状态优先级 | 探测结论 / 对齐结果 | 对齐结果优先 | 分支缺失但已按被审 PR head sha 对齐时，工作区就是真实交付，不再写 false（消除 marker/env 与 HEAD 矛盾） |
| marker `true` 语义 | 已对齐 / 仅分支存在 | 仅分支存在 | 已对齐另由 `branch_delivered_aligned` / `branch_delivered_head_check` 与 `GRAPE_DELIVERY_SHA` 判定，避免 `degraded_unverified` 被误当已交付 |

## 改动点
1. `src/domains/runtime/engine/repogit.py`
   - 新增 `_probe_remote_branch()`（True/False/None）与
     `_inspector_delivery_probe()`（交付分支口径 + 探测 + 基线检出决策，控制
     `ensure_issue_worktree` 膨胀）。
   - `ensure_issue_worktree()`：inspector 建树前探测交付分支；缺失时 `branch=base_branch`，
     `git worktree add --detach origin/<base>`，跳过归档 bundle 恢复；marker 在
     inspector 按 PR head sha 对齐**之后**写，`branch_delivered` 与最终 HEAD 同口径。
   - `_write_workspace_marker()`：支持 `branch_delivered` / `branch_delivered_hint`，并新增
     `branch_delivered_aligned` / `branch_delivered_head_check` 记录对齐核验结论
     （`branch_delivered=true` 仅=远端分支存在，不等于已对齐）。
   - 复用路径：`_baseline_checkout` 且 `reuse` 时强制 `checkout --detach origin/<base>`，
     再进入对齐，避免复用工位停在旧交付 sha 而 marker 谎报基线。
   - `_build_qa_delivery_env()`：仅 `branch_delivered=false` 且未对齐出交付 sha 时
     追加 env 两键（正常仍四键）。
2. `.grape/skills/qa/code-quality/qa-cli/references/qa-runbook.md`：Step A0b 判定与复核步骤。
3. `tests/runtime/test_issue_5139_remote_branch_delivery.py`：探测语义 / 缺失检出 / 复用 /
   env 契约 / coding 不探测 / **PR 维度（pr_number 有值、`.../pr-P/qa`）探测口径** /
   缺失但按 PR head 对齐时的状态一致性 / **复用强制基线检出（R1）** /
   **head 未核验（pr_query_failed）不标已对齐（R2）**。

## 测试
```bash
python3 -m pytest tests/runtime/test_issue_5139_remote_branch_delivery.py -q
python3 -m pytest tests/runtime/test_repogit.py tests/runtime/test_issue_3482_workspace_order.py \
  tests/runtime/test_issue_2245_git_writable.py tests/runtime/test_qa_delivery_env_contract.py -q
```

## 风险
- 探测增加一次远端分支列表调用：`authoritative=True` 走 `remote_only=True` 且
  `_branch_list_cache_get(refresh=True)` **恒 bypass 缓存**（成功 90s / 失败 30s 的
  复用只对非 authoritative 路径生效），即每个 inspector 工位建树新增一次 VCS 分支
  列表 API 调用。保留该行为以保证判定为实时远端状态（缓存会把刚推送的分支判缺失/
  刚删除的分支判存在）；如需降调用量，应另单做短 TTL 的 authoritative 缓存。
- 与 #2245 只读降级、#3482 时序约束耦合：回归用例覆盖；基线检出失败仍走既有只读/fail-closed 路径。