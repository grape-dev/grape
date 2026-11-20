# 方案设计：Issue #3604 tasks complete 跨会话误绑定与 self-report 冲正

## 改动点一：寻址优先级 + 归属校验生效（src/domains/runtime/routes/tasks.py `self_complete_task`）

现状（缺陷）：
```python
if user.get("auth_type") == "session_token":
    task_id = user.get("session_key") or ""   # body.task_id 被完全忽略
elif body.task_id:
    task_id = str(body.task_id).strip()
```
归属校验 `user["session_key"] != task_id → 403` 因 task_id 恒等于 session_key 而短路（死代码）。

改动（Spec Technical Approach 1/2）：
```python
_body_tid = str(body.task_id or "").strip()
if _body_tid:                                   # ① 显式 task_id 优先
    task_id = _body_tid
elif user.get("auth_type") == "session_token":  # ② 会话 token 回退 session_key（兼容既有调用方）
    task_id = user.get("session_key") or ""
else:                                           # ③ 用户级（JWT/API Key）必须显式 task_id
    task_id = ""
if not task_id:
    raise HTTPException(400, ...)
```
归属校验保持既有两条（本次只是使其真正可达）：
- 会话 token：`user["session_key"] == task_id and user["repo_key"] == task.repo_key`，否则 403「无权完成该任务（作用域不匹配）」（脱敏，不含任务归属细节）；
- JWT/API Key：目标任务 repo 必须在该用户托管仓库内，否则 403。

寻址语义：session_key 判等（当前签发口径 session_key=task_id），不读 `agent_tasks.runtime_session_id`（引擎会话续接指针，语义不同）。

## 改动点二：重复自报幂等 already（routes/tasks.py）

`set_task_signal` 返回「本次是否第一个落标记」。终态检查保持在前；对**未定案**（running/pending_self_report）但已 self_reported=1 的重复 complete：
- set_task_signal 条件写不落（旧 result_text 不动）；
- 响应增加 `already: true`，与终态幂等口径一致（Spec：重复 complete 默认 already:true 且不改旧值）。

## 改动点三：覆盖写 CAS（src/domains/runtime/engine/service.py 新增 `overwrite_task_result`）

```python
def overwrite_task_result(task_id, result_text, expected_result_text="") -> str:
    """Issue #3604：self-report 冲正——CAS 覆盖终态任务 result_text 与关联 event 结果。

    只改结果存储，不重放任何副作用（评论/回帖/stage/token 失效）。
    返回 overwritten / conflict。
    """
    with db_lock:                                   # 与 _set_task_late_result 同一锁/提交口径
        c = _rt_db.cursor()
        c.execute("SELECT event_seq FROM agent_tasks WHERE id=?", (task_id,))
        _event_seq = (c.fetchone() or (None,))[0]
        c.execute(
            "UPDATE agent_tasks SET result_text=? WHERE id=? "
            "AND status IN ('completed','failed') AND result_text=?",
            (result_text, task_id, expected_result_text))   # CAS：状态 + 旧值双条件
        _ok = c.rowcount > 0
        if _ok and _event_seq:
            c.execute("UPDATE events SET structured_output=?, result=? WHERE seq=?",
                      (result_text, result_text, _event_seq))
        _rt_db.commit()
    return "overwritten" if _ok else "conflict"
```
- 守卫：仅 completed/failed 可覆盖；cancelled/timeout_failed/非终态不进 CAS → conflict。
- events 同步仅在 agent_tasks CAS 命中后执行（同一锁内，防事件与任务结果不一致）。

## 改动点四：路由接入覆盖分支（routes/tasks.py）

`TaskSelfCompleteBody` 增加字段（Spec Technical Approach 4）：
```python
overwrite: bool = False
expected_result_text: str = ""
```
路由流程（在 cancelled 幂等检查之后、set_task_signal 之前）：
```python
if body.overwrite:
    if _svc.overwrite_task_result(task_id, result_text, body.expected_result_text or "") != "overwritten":
        raise HTTPException(status_code=409, detail={"code": 409, "message": "覆盖冲突：任务非终态或 result_text 与 expected_result_text 不匹配"})
    return {"ok": True, "task_id": task_id, "status": <当前状态>, "overwritten": True, "self_reported": True}
```
- result_text 复用既有结构化组装逻辑（覆盖值同样落结构化 JSON）；
- 不重放副作用、不改 status/completed_at（只冲正结论内容）。

## 改动点五：测试改写与新增（tests/runtime/test_task_complete.py）

| 用例 | 内容 | 断言 |
|------|------|------|
| t2（改写） | 会话 A（session_key=t_another）携带 body.task_id=B 的任务 | 403；B 状态与 result_text 不变 |
| t1/t4/t9（对齐单信号现行为） | 自报记录 + finalize_by_stream_end 收敛 | 响应 200 + pending_finalize；finalize 后 completed |
| 新增 t11 | body.task_id == 会话 token session_key（一致寻址） | 200 正常工作 |
| 新增 t12 | 双会话并发：A/B 各自 body.task_id complete，A 试图串写 B | A/B 各自成功；A→B 为 403 且 B 状态/结果不被串写 |
| 新增 t13 | 重复 complete（running + self_reported=1） | already:true；旧 result_text 不变 |
| 新增 t14 | overwrite=true + expected 匹配（completed + 关联 event） | 200 + overwritten:true；agent_tasks.result_text 与 events.structured_output/result 同步更新 |
| 新增 t15 | overwrite=true + expected 不匹配 | 409；存储不变 |
| 新增 t16 | overwrite=true 于 running 任务 | 409（CAS 不命中） |

## 决策记录
| 决策 | 选择 | 理由 |
|------|------|------|
| 覆盖成功后的 status | 保持原终态（不翻转 failed→completed） | Spec：只改结果存储；failed 任务的结论冲正不等于改判完成 |
| cancelled 任务 overwrite | 维持既有 cancelled 幂等早退（already:true，不进 CAS） | 单信号下取消是唯不可补挂终态（既有语义） |
| expected_result_text 空串 | 按 CAS 字面参与比对 | 纯 CAS 语义；self-report 任务 result_text 恒为结构化 JSON，空串只在占位场景命中 |
| 409 载荷 | `{"code":409,"message":"覆盖冲突…"}`（脱敏） | 不泄露任务当前 result_text 内容 |
