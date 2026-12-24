# Task — Issue #6746（M1：A + C）

- [x] A：agent.py 认领循环冲突分支改为以在跑账本为唯一真源，幽灵槽清槽接管；退回携带 run_token + session_conflict。
- [x] C：client/RequeueBody/route 透传 `session_conflict`。
- [x] C：service `_requeue_session_conflict` 独立计数判死 / 活跃度守卫放行 / 基线不刷新 / 池路由排除拒绝引擎 / errors 留痕；旧库缺列按 errors 续算。
- [x] A 测试：幽灵槽接管不退回；正常在跑冲突仍退回（回归硬门禁）。
- [x] C 测试：独立计数递增与排他引擎、基线不变；连续 3 次落 failed「会话槽异常」；旧库计数可达阈值；活跃度守卫放行冲突回炉。
- [ ] 随后批次：B（槽单一真源 + 看门狗遍历槽）、D（requeue_task 锁范围收窄）。