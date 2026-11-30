# Plan: Issue #5139 — qa 工作区远端分支交付状态校验

## 设计决策
| 决策 | 选项 | 选择 | 理由 |
|---|---|---|---|
| 探测范围 | 全 agent / 仅 inspector | 仅 inspector（qa） | coding 的 `feat/issue-N` 尚待推送，缺失是正常起点，探测会误伤 |
| 探测判据 | VCS commits 404 / 分支列表 | 权威远端分支列表（`_classify_work_branch(authoritative=True)`） | 与 404 等价且复用既有缓存/分页截断保护；失败返回 None 不与「不存在」混淆 |
| 缺失处理 | 检出基线 / 保留占位+标记 | detached 检出基线 + 标记 | 不造占位分支；detached 避免多 Issue 争用同一基线本地分支 |
| 状态暴露 | env / 元数据 | 两者都写 | env 供 agent 机读，元数据供跨轮/离线核对 |

## 改动点
1. `src/domains/runtime/engine/repogit.py`
   - 新增 `_probe_remote_branch()`（True/False/None）。
   - `ensure_issue_worktree()`：inspector 建树前探测；缺失时 `branch=base_branch`，
     `git worktree add --detach origin/<base>`，跳过归档 bundle 恢复，写 marker。
   - `_write_workspace_marker()`：支持 `branch_delivered` / `branch_delivered_hint`。
   - `_build_qa_delivery_env()`：仅 `branch_delivered=false` 时追加 env 两键（正常仍四键）。
2. `.grape/skills/qa/code-quality/qa-cli/references/qa-runbook.md`：Step A0b 判定与复核步骤。
3. `tests/runtime/test_issue_5139_remote_branch_delivery.py`：探测语义 / 缺失检出 / 复用 /
   env 契约 / coding 不探测。

## 测试
```bash
python3 -m pytest tests/runtime/test_issue_5139_remote_branch_delivery.py -q
python3 -m pytest tests/runtime/test_repogit.py tests/runtime/test_issue_3482_workspace_order.py \
  tests/runtime/test_issue_2245_git_writable.py tests/runtime/test_qa_delivery_env_contract.py -q
```

## 风险
- 探测增加一次远端分支列表调用：复用 `_branch_list_cache`（成功 90s / 失败 30s）。
- 与 #2245 只读降级、#3482 时序约束耦合：回归用例覆盖；基线检出失败仍走既有只读/fail-closed 路径。