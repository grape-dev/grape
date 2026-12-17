# Issue #6833 — 运行驾驶舱布局 / 数据渲染错乱

## 目标

运行驾驶舱（observability）在接口降级、字段缺失或局部刷新失败时，页面不再整块错位、
不再把「没拿到数据」画成 0，单模块异常不扩散到整页。

## 范围（In Scope）

- `/api/obs/overview` 的数据契约：与 `/api/dashboard/ops/overview` 对齐 degraded 语义。
- `/api/dashboard/ops/overview` 的任务段计数：降级时不下发误导性 0。
- `ObservabilityView.vue` 总览（overview）与设备（devices）两个大 Tab 的数据消费、
  模块级空态、页面级错误边界、保留上一份有效快照并标注 stale 时间。
- 响应式断点：1280 / 1440 / 窄屏下 KPI 栅格、图表栅格、worker 卡片栅格的列数收敛。
- 前端静态资源版本锚点（bundle 源指纹棘轮 + all-views.css 指纹棘轮）同步抬档。

## 范围外（Out of Scope）

- 页面视觉重设计、新增图表类型、指标口径重新定义。
- 数据库结构迁移；`ops/overview` 全局 db_lock 性能专项（#6829）。
- 其它 dashboard 接口改造。

## 验收标准

- [ ] 单接口 5xx 或某段 degraded 时，仅对应模块显示空态/异常提示，其余模块正常，整页不白屏。
- [ ] 字段缺失或类型异常时卡片显示 `—` 而非误导性 0；恢复后数值稳定不回跳。
- [ ] `/api/obs/overview` 与 `/api/dashboard/ops/overview` 的字段与前端消费字段一一对应，有契约测试。
- [ ] 1280 / 1440 / 窄屏断点下栅格列数收敛，无溢出/重叠。
- [ ] 前端资产版本 ratchet（`tests/api/test_frontend_cache_version_ratchet.py`、
      `tests/api/test_frontend_bundle_source_ratchet.py`）全绿。
- [ ] 现有测试通过，新增回归覆盖字段缺失 / degraded / 5xx 三类场景。