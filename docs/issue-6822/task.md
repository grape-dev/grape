# Issue #6822 Task 拆解

- [x] 1. 红测试：`tests/mgmt/test_issue_6822_probe_stale_fuse.py`（熔断不删除 / 事件总线 payload / 两路信号 / 批次夹取 / 指标与审计）。
- [x] 2. 绿实现：新增 `probe_stale_observability` 指标模块并注册。
- [x] 3. 绿实现：`_probe_stale_repos` 保留不删除基线、404 熔断观测 + 事件总线发布 + 批次可配；`EVENT_TYPES` 补 `probe_stale_fuse`。
- [ ] 4. 回归：相关 pytest 子集与 `scripts/check-arch.py`。
