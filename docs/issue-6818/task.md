# Task — Issue #6818

1. [x] 切片1：runtime/public `read_health_score` 只读入口 + dashboard get_ops_overview 只读消费（红→绿）
2. [x] 切片2：`_snapshot_task_rows` 键集分页取行 + 对齐索引迁移（锁粒度页化，口径不变）
3. [x] 切片3：契约测试（无档 None / GET 不写表 / 分页聚合等价）
4. [x] 全量回归（目标域测试集跑过；全仓 collect 因缺 cubesandbox 依赖的环境性收集错误跳过）
