# Task: Issue #6336

- [x] 表迁移 `issue_external_sync`（202612070004）+ table_ownership 登记
- [x] 补挂状态机（pending/syncing/synced/failed）+ 指数退避 + 补偿
- [x] 请求周期降级（预分配号 + pending 行 + 2s 巡检调度）
- [x] 后台 worker：权威查重 → 成员预校验 → 建单 → 卡键迁移 + 建档 + 场景/流水线收尾
- [x] issues detail 透出 external_sync
- [x] 测试 `tests/runtime/test_issue_3561_issue_create_async_attach.py`（6 用例全绿）
- [x] 回归：test_issue_3349 / test_issue_4450 全绿；make lint / check-arch PASS
