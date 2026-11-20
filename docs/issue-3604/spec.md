# 需求文档（Spec 对齐）：Issue #3604

> 来源：Issue #3604 + Issue Agent 已发布 Spec（Issue 评论 id 202540469）。本文件为编码前的需求锚定，与 Spec 一致，不引入新范围。

## 目标
让 `tasks complete` 只作用于调用方显式指定的任务：

- 会话 token 不能被用于完成其他会话的任务（并发多会话 + token 快照错配时防跨会话误关他人任务）；
- 首次 self-report 固化的结果在显式请求下可安全冲正（CAS 覆盖，防错误结论永久固化）。

## 范围（In Scope，Spec 五条实施项）
1. **寻址优先级**（`src/domains/runtime/routes/tasks.py` `self_complete_task`）：body.task_id 非空即作为目标；缺失时才会话 token 回退 session_key；两者皆无 → 400。
2. **归属校验**：会话 token 要求 `user["session_key"] == 目标 task_id` 且 `user["repo_key"] == task.repo_key`，不一致返回 403（错误信息脱敏，不泄露任务归属细节）。校验用 session_key（当前签发口径 session_key=task_id），不误用 `agent_tasks.runtime_session_id`（引擎会话续接指针，语义不同）。
3. **幂等/冲正**（`src/domains/runtime/engine/service.py`）：
   - 无覆盖参数的重复 complete：already:true，旧 result_text 不被静默改动；
   - 新增 `overwrite=true` + `expected_result_text`：以 CAS 方式 `UPDATE ... WHERE id=? AND status IN ('completed','failed') AND result_text=?` 同步 agent_tasks.result_text 与关联 events.structured_output/result，冲突返回 409；只改存储，不重放副作用（评论/回帖/stage/token 失效）。
4. **契约**：`TaskSelfCompleteBody` 增加 `overwrite: bool=false`、`expected_result_text: str=""`；覆盖成功响应增加 `overwritten: true`。
5. **测试**：改写 `tests/runtime/test_task_complete.py` t2（现断言以「忽略 body.task_id」为前提），新增双会话并发与覆盖冲突用例。

## Out of Scope（Spec 明确不改）
- token 签发/刷新机制（#2411 旧快照问题不在此修复）。
- 不重放评论/回帖等完成副作用。
- 不新增任务表字段（复用现有字段做条件写）。

## 验收标准（Spec Acceptance Criteria）
- [ ] 会话 A 携带会话 B 的 task_id 调用 complete → 4xx，B 的状态与 result 不变
- [ ] body.task_id 与会话 token 的 session_key 一致时正常工作
- [ ] 重复 complete 默认返回 already:true，旧 result_text 不被静默改动
- [ ] `overwrite=true` 且 expected_result_text 匹配时覆盖 result_text 与关联 event；不匹配返回 409
- [ ] 双会话并发 complete 互不串写；现有测试通过

## 已知基线事实（编码前核实）
- `self_complete_task` 现寻址：会话 token 无条件取 `user["session_key"]`，body.task_id 被忽略（routes/tasks.py:342-343）；归属校验代码存在但被该寻址短路成死代码。
- `set_task_signal` 仅 `WHERE self_reported=0` 条件写 result_text（service.py:4113-4114）→ 首次 self-report 后结果固化，重复 complete 返回 ok 但旧值不动。
- 基线分支该测试文件 t1/t4/t9 断言与「单信号收尾」设计（stream-end-finalize-single-signal-design.md：自报只记录结论、终态由引擎流结束定案）不符，改动前已红（响应 status=running + pending_finalize）。本次按现行为改写断言（自报记录 + finalize_by_stream_end 收敛 completed），属 Spec 第 5 条「修改/新增」范围。

## 风险与缓解（Spec）
| 风险 | 缓解 |
|------|------|
| 既有调用方省略 task_id | 保留会话 token 回退 session_key 的兼容路径 |
| 覆盖写并发竞争 | expected_result_text CAS + 冲突 409 |
| 事件与任务结果不一致 | 同一锁内（同一事务）更新 agent_tasks 与 events |
| 历史用例固化错误前提 | 明确改写 t2 断言为 4xx 拒绝 |
