# Issue #7862 — 任务拆解

- [x] 基线阅读与 6 接口耗时链路拆解（根因见 plan.md §1）
- [x] runtime public 批量原语：`get_health_scores` / `engine_cap_flags_batch` / `engine_cap_tags_sorted_batch` / `runtimes_by_credentials_full`
- [x] agent-runtimes 健康分/标签批量附加 + `_rt` 遮蔽修复 + 请求内缓存 + 注册表无锁快路径
- [x] runtime-devices 设备装配批量取数与 descriptor 清单去重
- [x] agent-runtimes/{rid} 详情短路径（only_id + 跳过设备装配）
- [x] engines/meta 响应缓存
- [x] machine-health 概览实例名批量派生
- [x] refresh 本机探测并发单飞
- [x] 回归/行为测试 `tests/runtime/test_issue_7862_slow_endpoint_batching.py` + CI lint.yml 登记
- [x] 静态门禁与相关既有测试执行
- [ ] 部署后同一监控口径 24h 复测并回填对比数据
