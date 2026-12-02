# Plan: Issue #5325 — local-* 哨兵豁免 / 派发归一 / 持久化熔断

## 设计决策
| 决策 | 选择 | 理由 |
|------|------|------|
| 哨兵识别 | 纯命名语义 `local-*`（`src/kernel/baseline_naming.py`） | `origin/local-*` 可能在 mirror 中存在，不能靠 show-ref 判断 |
| 校验豁免 | 命中哨兵直接跳过 fetch/rev-list/SHA，只做归属/设备一致性留痕 | 治标防误杀；不抛 `WorkspaceBaselineError` |
| 派发归一 | `resolve_work_branch` 回落仓库默认分支；`get_scene_work_branch` 读取侧丢弃历史哨兵 | 治本，避免脏值落进任务 env / marker |
| 熔断持久化 | 从 `agent_tasks.errors` 按 repo+issue+error_type 统计窗口内次数；升级标记写回失败记录 | 跨进程/跨设备累计，复用既有 needs-human/awaiting-input 停派机制 |

## 实现落点
1. `src/kernel/baseline_naming.py`：共享 `local-*` 判定。
2. `src/domains/runtime/engine/repogit.py`
   - `_resolve_base_branch`：哨兵按非基线，回落真实基线并留 `workspace.baseline_sentinel`。
   - `_validate_issue_baseline`：哨兵跳过 SHA 比对，校验 marker 归属/设备一致性。
   - `_default_base_branch` / `_write_workspace_marker` / `resolve_work_branch`：纵深防御。
3. `src/api/session_store.py`：`get_scene_work_branch` 历史脏值兼容。
4. `src/domains/runtime/engine/service.py`：持久化失败统计 + 升级标记，保留进程内回退。

## 测试
- `tests/runtime/test_issue_5325_local_baseline_sentinel.py`
- `tests/runtime/test_issue_5325_baseline_breaker.py`
- 回归：4410 / 4023 / 5056 / 5180 / 2514 / 2245 / 3482。