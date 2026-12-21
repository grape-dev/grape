# Tasks: Issue #6719

- [x] `service.claim`：广播关闭池分支按 `pool_engine_ids` 非空放行，移除 `pool_explicit` 依赖
- [x] `service._claim_by_tag_plan` / `claim_by_tag`：候选收窄与提前返回同步移除 `pool_explicit` 依赖
- [x] `service._classify_unclaimed_reason`：显式池广播探测 + 容量优先（满载仍 `all_busy`）
- [x] `service._fail_task_pool_unclaimed`：`broadcast_disabled` 显式文案 + 开关/claimer 指引 + 机器码
- [x] `service._check_stale_queued_tasks`：显式池 900s 安全网与分类器同口径，满载按容量宽限收口
- [x] `queue_starve`：`broadcast_disabled` 统一常量、`probe_claim_candidates(engine_ids=...)`、容量维度、sweeper 复用
- [x] `engine_select`：池构造排除 `broadcast_enabled=0`，仅剩关闭广播引擎时按最小 runtime_id 单元素定向
- [x] 新增/更新测试覆盖认领放行、归因桶、回收复用、派发排除
- [x] 运行相关 pytest、lint、自审查与敏感信息增量扫描