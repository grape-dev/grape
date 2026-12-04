# Plan: Issue #4846 实现方案

## 写口（scheduler.py）

1. `_last_runtime_id_from_errors(errs)`：从 errors 诊断槽解析 last_runtime_id
   （倒序取第一个 >0 的整数值）。
2. `_requeue_no_progress`：`errs.append(diagnostic)` 改为追加重派条目副本并
   写入 `last_runtime_id = 当前 runtime_id or 前一轮保留值`；UPDATE 语义不变
   （仍归零 runtime_id、复位 started_at）。
3. `_finalize_no_progress`：
   - 读取时计算 `_last_rid = 当前 runtime_id or last_runtime_id`；
   - 收口确认 failed 后，若原 runtime_id=0 且 `_last_rid>0`，回填
     `UPDATE agent_tasks SET runtime_id=? WHERE id=? AND status='failed' AND COALESCE(runtime_id,0)=0`；
   - `record_task_failed(..., _last_rid, "no_progress")` 归因非 0。
   - busy 槽释放在 update_task_status 终态写入时按当时 runtime_id 完成
     （重派路径已在回炉时 release_busy_slot），回填不触发二次释放。

## 读口（routes/runtime.py）

4. `_terminal_task_ids_by_event_engine(cursor, rids, status)`（单一来源）：
   - 候选集：`runtime_id=0 且 event_seq>0 且终态`（status 非空时再过滤）；
   - 批量查 `events.runtime`（claim 时回填的真实引擎实例名）；
   - `resolve_instance_id(name)` 解析归属，命中 rids 集合的任务 id 返回。
5. `list_runtime_tasks`：`runtime_id=?` 扩为 `(runtime_id=? OR id IN (fallback))`。
6. `list_credential_tasks`：`runtime_id IN (rids)` 同样扩兜底集合；
   `rids` 为空仍提前返回空。

## 测试（tests/runtime/test_issue_4846_no_progress_attribution.py）

- 重派写入 last_runtime_id；未认领轮次沿用旧值；
- ghost-running（started_at=NULL）收口回填 + 指标归因（spy 断言非 0）；
- 全链路 sweep（retries=1）：重派 → 未认领 → 收口，任务行 runtime_id 回填；
- 设备视图：兜底计入 / status 过滤一致 / 其它引擎与非终态不误入；
- 凭据视图：兜底计入 / 其它凭据不误入；正常 runtime_id>0 任务照常可见。

## 风险与回滚

- 读口兜底仅 runtime_id=0 终态小子集，批量查询，无 N+1；
- 回填只动 `status='failed' AND runtime_id=0` 行，幂等；
- 回滚 = revert 单 commit 即可，无 schema/迁移依赖。
