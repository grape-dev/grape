# Tasks: Issue #6586

- [x] 直投（未声明 queue）引擎不可达转持久排队；显式 queue=false 保持失败
- [x] listener 异步失败与同步路径同口径，聚合重排不被覆盖
- [x] 失败事件结构化诊断（code/phase/target_node/retryable/suggested_action）
- [x] pipeline 视图失败事件 failure_info / logs / result_ref 兜底
- [x] A2A 契约文档更新
- [x] 新增直投失败收口与诊断字段测试，关联回归通过
