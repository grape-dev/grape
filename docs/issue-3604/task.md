# 任务拆解：Issue #3604

| # | 任务 | 产出 | 验证 |
|---|------|------|------|
| 1 | 需求锚定 + 方案设计（Spec 对齐） | docs/issue-3604/{spec,plan,task}.md | 与 Spec 评论一致 |
| 2 | 红测试：t2 改写（跨会话 body.task_id → 403）+ t11-t16 新增 | tests/runtime/test_task_complete.py | 新寻址下 t2 转绿 / 现寻址下红 |
| 3 | 绿实现：寻址优先级 body.task_id > session_key 回退 | src/domains/runtime/routes/tasks.py | t2/t11/t12 绿 |
| 4 | 绿实现：重复自报 already:true（set_task_signal 返回值接线） | src/domains/runtime/routes/tasks.py | t13 绿 |
| 5 | 绿实现：service.overwrite_task_result CAS + 路由 overwrite 分支 + 契约字段 | service.py + routes/tasks.py | t14/t15/t16 绿 |
| 6 | 对齐基线已红用例（t1/t4/t9 单信号断言：自报记录 + finalize 收敛） | tests/runtime/test_task_complete.py | 全文件绿 |
| 7 | 回归：test_task_complete.py 全量 + 相关 suite（test_direct_selfreport_finalize / test_cascade_selfreport_2524 / test_issue_537） | — | pytest 0 fail |
| 8 | 自审查（5 轴）+ 前置增量检查（黑名单拦截 + 敏感扫描） | — | 两条通过 |
| 9 | push + 建 PR（base=arch-weekly-11-zj）+ Issue 评论 + A2A QA | PR | 链路完整 |
