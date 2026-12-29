# Issue #7751 Plan — 遗留派发入口回退 + 运行侧适用性分级

## 方案

1. **派发侧基线解析与标记**（`event_pipeline.py`）
   - `_inject_work_branch_env(env_extra, repo_key, issue_id, where, evt=None, scene_id_override="")`：
     - 场景解析成功（PR 订阅按订阅场景读取）：写 `GRAPE_WORK_BRANCH`，不写来源标记；
     - PR 伪卡片（`pr_<N>` / `pr_<N>_<scene>`）或带 PR 订阅上下文的任务无场景基线：
       从事件 payload 的 `target_base_ref`（优先）或 `delivery_ref` 回退并落
       `payload:*`/`env:*` 来源；
     - 仍无可回退：标 `GRAPE_WORK_BRANCH_NOT_APPLICABLE=pr_pseudo_no_baseline`，
       清掉 `MISSING`/`RESOLVE_FAILED`/来源标记，绝不写空值；
     - 普通任务空返回保持 `GRAPE_WORK_BRANCH_MISSING=1`（既有语义）。
   - `_inject_scene_env` 声明基线写入收口到 `_set_work_branch_env`，统一清理不适用标记。
   - `_enqueue_pipeline_task` 把 `evt` 与订阅场景传入基线解析；`is_scene_recommend` 且
     无确定基线时置 `GRAPE_WORK_BRANCH_NOT_APPLICABLE=scene_recommend_pending`，有基线时
     清除标记。
   - `build_task_env(..., evt=None)`：直连/失败快照/重派携带事件时同源回退；事件 payload
     带 `scene_recommend` 且无基线时同样标 not-applicable。`events.py` 重派调用传入 `evt`。

2. **运行侧契约适用性**（`executor.py`）
   - `_RUNTIME_CONTRACT_NOT_APPLICABLE_ENV` 增加 `GRAPE_WORK_BRANCH`。
   - 新增 `_work_branch_not_applicable(...)`：仅当无声明基线、无注入/回退基线时判定；
     命中派发 not-applicable 标记，或无 Issue 上下文的 PR 伪卡片（有 PR_NUMBER/
     GRAPE_PR_TICKET_ID）时返回 True。
   - `_apply_runtime_env_contract`：不适用时加入 `_not_applicable` 并跳过缺失/默认回退
     告警；有声明基线（含无 Issue 上下文的 PR 伪卡片）走补齐/不一致告警并收敛到声明；
     告警文案与独立计数维度保持不变。

3. **回归测试**（`tests/runtime/test_issue_7751_work_branch_grading.py`）
   - a2a_event/PR 伪卡片注入（target_base_ref、delivery_ref、无基线豁免）；
   - PR 订阅（含关联 Issue）无场景基线豁免；scene_recommend 初始派发标记；普通
     issue_opened 保留缺失；
   - build_task_env 重派携带事件同源回退；
   - 运行侧 not-applicable 独立计数、无 WARNING，正常 issue 仍告警。

## 风险与缓解
| 风险 | 影响 | 缓解 |
|---|---|---|
| 豁免过宽掩盖真缺失 | 中 | 仅对可证明无场景/无绑定的结构场景豁免；有声明基线不豁免且仍告警不一致 |
| payload 回退旧基线 | 中 | target_base_ref 优先并记录 `GRAPE_WORK_BRANCH_SOURCE`，场景声明仍可覆盖 |