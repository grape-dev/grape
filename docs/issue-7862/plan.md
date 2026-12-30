# Issue #7862 — 方案设计

## 1. 根因拆解

### 1.1 `GET /api/settings/agent-runtimes`（438 次 / p95 11.1s / 累计 1306s）
- 后端主循环对每个可见引擎逐条调用 `get_health_score`（每条一次 `runtime_health_scores` 查询 + session 态查询，全部排队进进程级 DB 锁）。
- 引擎标签逐条查询 `engine_cap_flags`；且 `get_agent_runtimes` 内 `_rt` 被 `for _rt in cached:` 循环变量遮蔽为 dict，`_rt.read_all_any` 恒抛 `AttributeError` 被吞掉，导致列表页 `tags` 恒为空。
- 设备视图 `_build_runtime_devices` 对每个凭据逐条查 `agent_runtimes`，再对每个引擎逐条查 `engine_cap_tags_sorted`。
- 个人组织分支对每个跨组织引擎调用 `is_org_personal`（未缓存）；同行重复调用 `sandbox_engine_names()` / `worker_code_version()`。
- 详情接口复用本函数并全量构建设备视图。

### 1.2 `GET /api/engines/meta`（1267 次 / p95 2.8s / 累计 659s）
- 请求路径本身仅 11 份 descriptor，主要耗时来自共享进程级 DB 锁的排队（被 agent-runtimes / runtime-devices 的大量逐条查询挤占）。
- 每次请求重算完整响应 payload；高调用链路上 `get_registry()` 每次获取互斥锁。

### 1.3 `GET /api/settings/agent-runtimes/{rid}`（65 次 / p95 6.5s / 累计 121s）
- 详情直接调用全量列表接口（含设备视图聚合、全部引擎字段派生），只取其中一行。

### 1.4 `GET /api/settings/runtime-devices`（114 次 / p95 3.6s / 累计 120s）
- 与 agent-runtimes 共用设备装配逻辑：逐凭据查引擎行 + 逐引擎查标签（N+1）。
- 每个设备重复调用 `get_registry().device_type_engines()`。

### 1.5 `GET /api/settings/agent-runtimes/refresh`（15 次 / p95 10.1s / 累计 36s）
- 每次请求同步执行本机发现 + 子进程探测 + 技能扫描 + 落库；并发刷新重复执行同一份约 10s 探测。
- 单次探测受 `ACP_CHECK_TIMEOUT * 2 + MODEL_CALL_TIMEOUT + 5` 总预算约束。

### 1.6 `GET /api/runtime/admin/machine-health`（55 次 / p95 2.9s / 累计 59s）
- 健康分已是批量读档，但 `runtime_instance_name(rid)` 逐引擎查询一次（N 次）。

## 2. 修复措施

1. **批量取数收敛 N+1**
   - 新增 runtime public 批量原语：`get_health_scores`（复用既有批量读档 + 批量 session 态）、`engine_cap_flags_batch`、`engine_cap_tags_sorted_batch`、`runtimes_by_credentials_full`（分块 IN 查询）。
   - agent-runtimes 主循环改为循环结束后批量附加健康分与标签；设备视图先批量取引擎行与标签再装配。
   - 修复 `_rt` 遮蔽导致 tags 恒空的问题；现按 `engine_capabilities(enabled=1)` 正常下发。
2. **详情短路径**
   - 抽出内部实现 `_get_agent_runtimes_impl`，新增私有参数 `only_id` 与 `include_devices`；路由入口签名与行为不变。
   - 详情接口仅派生目标行并跳过设备视图装配；可见性判定口径完全复用。
3. **去重复计算**
   - `is_org_personal` 在单次请求内缓存；`sandbox_engine_names` / `worker_code_version` / descriptor 设备类型清单按请求只取一次。
   - `get_registry()` 增加无锁快路径（双重检查），降低高频读取的互斥锁竞争。
   - engines/meta 按 registry 实例身份缓存响应 payload（registry 单例不变则复用）。
4. **machine-health 实例名批量派生**
   - 新增 `runtime_instance_names`，一次 `runtimes_for_instance_scan` 扫描生成 `{runtime_id: instance_name}`，替代逐台查询。
5. **refresh 单飞**
   - `probe_and_persist_local_runtimes` 增加 in-flight 合并：并发调用共享同一轮探测结果（返回深拷贝隔离调用方），完成后顺序调用仍重新探测以保持手动刷新语义。
6. **语义保护**
   - 不改变响应字段键集、筛选/分页/可见性/健康统计口径；agent-runtimes 标签修复使字段回到既有契约（原本因变量遮蔽恒为空）。

## 3. 测试与验证
- 新增 `tests/runtime/test_issue_7862_slow_endpoint_batching.py`（5 用例）：
  - agent-runtimes 使用批量健康分/标签且字段正确；
  - 详情接口不构建设备视图；
  - engines/meta payload 缓存命中；
  - machine-health 使用批量 instance_name；
  - refresh 并发单飞且顺序调用仍重新探测。
- 既有可见性/筛选/健康分/引擎元数据/machine-health 回归套件与静态门禁（import 边界、未定义名、重名定义、U822/F811、锁与 IO 模式）执行结果记录于 PR。
- 24h 前端监控复测需部署后按同一 `faro.tracing.fetch` 口径采集（见阶段目标）。

## 4. 阶段目标与约束
- 高调用核心接口目标 p95 ≤ 1s；refresh 单次探测受本机探活总预算约束，阶段目标为并发单飞 + 探活预算内完成，进一步降低需将探测异步化（超出本单范围）。
- 24h 复测窗口需上线后累积，本单交付代码与回归证据，监控对比数据由部署后阶段补齐。
