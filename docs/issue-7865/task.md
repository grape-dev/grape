# Issue #7865 Tasks

- [x] dashboard：最近事件/引擎查询收敛、元数据短 TTL 缓存、host detail 复用、事件指标单 SQL
- [x] overview：任务窗口下推、用量 SQL 聚合、精确窗口兜底
- [x] alerts：scope 单次解析、OR 谓词互斥拆分、事件列表合并
- [x] slo：scope 复用、rollup 批量 series 分组
- [x] 回归测试：tests/insight/test_issue_7865_slow_api_governance.py
- [x] 既有相关测试验证：overview/slo/alerts/gap/dashboard 相关用例
- [x] QA 复审修复：移除测试注释、用量秒级桶精度、管理台 SLO repo 维、alerts 锁内 fetch 与 scope 对象化、死代码清理
- [x] QA 第三轮修复：SLO 跨窗口单次 series_multi、repo_dims/scope 去重、list_events 锁外 fetch、告警计数/规则短 TTL 缓存、公开 alert_scope、dashboard 并发池与加锁 LRU 缓存、dashboard/overview 原语合并、二/三期拆单清单与实测证据
- [x] 发布 PR 并通知 QA