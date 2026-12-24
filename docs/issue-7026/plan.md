# Issue #7026 方案：completed_no_handoff 区分「真断链」与「已自愈」

> 需求 Spec 见 Issue #7026 评论（id 210607569，评级 ready / 二次门禁 go），本文只记实现方案与切片。

## 目标

带过 `HANDOFF_MISSING` 的任务在续跑轮成功交棒后，终态写入 `HANDOFF_RECOVERED`；
`alerts_completed_no_handoff_split` 排除已恢复任务；文案/文档与实现对齐。

## 实现切片

1. **标记与 pin（handoff_guard.py）**
   - 新增 `HANDOFF_RECOVERED_CODE`；`HANDOFF_CARRY_CODES` 收敛为一处定义，成员含 RECOVERED；
   - `_store_resume_entry` 的 `keep_codes` 由 `HANDOFF_CARRY_CODES` 派生，支持写入时取代
     `HANDOFF_RESUME_SKIPPED`（过程结论被终态事实取代，pinned ≤4 + MODEL_CONFIG_ALERT = 5 槽）；
   - 新增 `mark_handoff_recovered(task)`：errors 预过滤（无 MISSING/ALERTED 直接返回，
     不调 `check_task_handoff`）→ 仅 `status==ok` 判自愈（not_required / fail-open 不判）→
     幂等去重 → 写入 `{error_code, from, attempt, at}`，全程吞异常。
2. **单点收口（service.complete_task）**：`_task_terminal_status == "completed"` 且终态写入
   （`update_task_status`）之前调用一次；失败/blocked/瞬时重试路径天然不经过（终态非
   completed 或提前 return）。
3. **指标口径（runtime/public/__init__.py）**：新增 `HANDOFF_RECOVERED_SIGNATURE`；
   `alerts_completed_no_handoff_split` SQL 加 `errors NOT LIKE '%HANDOFF_RECOVERED%'`，
   docstring 写明口径 = 缺交接且未恢复。
4. **文案同步（同 PR）**：insight 种子规则 description 去掉「平台默认已自动补派下游」；
   docs/weekly-13 的 `COMPLETED_NO_HANDOFF` 统一为 `HANDOFF_MISSING` 并补 RECOVERED；
   deploy/alerts.yml 仅改 description。

## 测试 seam

公开接口：`handoff_guard.mark_handoff_recovered` / `complete_task` 终态收口 /
`runtime.public.alerts_completed_no_handoff_split` / 种子规则 SEED_RULES 文案。

## 不做

无 DDL、无新表、不调 TASK_ERROR_SLOTS、不清除原始 MISSING/ALERTED 条目、
不在 routes/tasks.py 或 _finalize_stream_end 内写第二份恢复判定。
