# Issue #6900 Plan：resume 派发复用统一 A2A 解析

## 改动点
1. `src/domains/runtime/routes/issues.py`
   - resume 路由：db_lock 内先取同 repo_key+issue_number 全部终态行快照（id/status/completed_reason/completed_at），再置 processing。
   - 派发段改用 `src.api.a2a_dispatch` 的 `resolve_a2a_dispatch_target(0)` → verified 短路 → `dispatch_a2a`（`asyncio.to_thread` + `_dispatch_timeout_seconds()`，带 X-Bot-Token）。
   - 失败（A2ADispatchError / 传输异常 / A2A 返回非 ok）：db_lock 内按快照回滚原终态、不写 stage、记 ERROR、计数、抛 422/502 结构化 detail。
   - `set_issue_stage(..., "resume")` 移至派发成功后；replay 逻辑保持原位。
   - 新增 `issue_resume_redispatch_failed_total{status,source}`（`_ensure_issue_resume_fail_counter` 幂等注册，参考 events.py `_ensure_emit_fail_counter`）。
2. 测试
   - 新增 `tests/runtime/test_issue_6900_resume_redispatch.py`：短路 / 成功接管 / 失败回滚（4xx→422、5xx→502）/ 指标 / 双入口一致性。
   - 调整 `test_issue_4238_issue_failed_status.py`、`test_issue_1741_cancel_revival.py` 中 patch `urllib.request.urlopen` 的旧 seam 至新 seam。

## 测试 seam
公开 HTTP 接口 `POST /api/issues/{id}/resume`（直接调路由函数），mock `src.api.a2a_dispatch.resolve_a2a_dispatch_target` / `dispatch_a2a` 模块属性。

## 提交拆分（TDD 红/绿）
1. `test(#6900): resume 重派统一解析先写失败测试`（红）。
2. `feat(#6900): resume 重派复用统一 A2A 派发解析（回滚/指标/阶段后移）`（绿）。
