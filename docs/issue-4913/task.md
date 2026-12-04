# Issue #4913 任务拆解

- [x] 稳定 fingerprint 与跨窗去重
- [x] closed/终态拒发与审计
- [x] run_id 全局唯一注册表与冲突错误
- [x] UTC 时间与附件清单统一口径（事件写入 UTC + 指纹/读侧附件归一化；AC4 降级范围见 spec）
- [x] 契约字段同步
- [x] 新增测试 `tests/runtime/test_issue_4913_dispatch_idempotency.py`
