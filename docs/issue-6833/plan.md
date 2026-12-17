# 方案设计 — Issue #6833

## 1. 病根

页面「乱」有两个可证来源，都不在样式本身：

- **数据面**：`/api/obs/overview` 的三段查询各自 `except` 吞成空列表/0。空列表同时表示
  「窗口内没有任务」和「这次没读到」，前端拿到的 `kpis.queue_depth`、`kpis.tokens`、
  `charts.*` 在两种情形下完全一样，只能画 0 —— 卡片于是在 0 与真实值之间跳。
  `/api/dashboard/ops/overview` 已有 `degraded` 段名机制，但任务段的计数在降级时仍是 0，
  前端没有对应判据（worker/runtime 段有）。
- **展示面**：总览失败即覆盖整页（`d = results[0] || {}`），一次失败把卡片刷成 0；
  图表没有模块级空态，`degraded` 的段照画空坐标系；KPI/图表/worker 卡片栅格只有
  `auto-fit`，没有断点，窄屏被压成窄条。

## 2. 数据契约（两端对齐）

统一的段名与语义：

| 段名 | 来源 | 失败时的下发值 |
|------|------|----------------|
| `tasks` | `agent_tasks`（runtime 域原语） | `kpis.queue_depth/success_rate/p95_duration_s = null`；`charts.task_outcome = null` |
| `tokens` | `obs_llm_usage` | `kpis.tokens = null`；`charts.token_trend = null`（无 rollup 时）、`charts.model_share = null` |
| `engines` | `runtime_credentials`（runtime 域原语） | `kpis.engines_online/engines_total = null` |

- 响应新增顶层 `degraded: string[]`，与 `/api/dashboard/ops/overview` 同形（段名数组）。
- 空范围（可见仓库为空）不是降级：`_fetch_*([])` 直接返回空且视为成功，仍下发 0/[]。
- rollup 趋势供给成功时趋势段不算降级（另一条数据源），但 `model_share` 只来自直查，
  直查失败即 null。
- `/api/dashboard/ops/overview` 的任务段：降级时 `status_counts/issue_stats/today/by_source/
  in_progress/stuck_count` 下发 null，列表字段保持 `[]`（`events_view` 按 `or []` 消费，不受影响）。
- 服务层整体失败仍是 500 `{code, message}`（前端错误边界接管整页）。

## 3. 展示侧

- **页面级错误边界**：`loadOverview` 不再用 `|| {}` 覆盖快照。整份失败 → 保留上一份
  有效数据 + 顶栏 stale 时间；一次都没成功过才进错误页。首次加载态只在无快照时出现。
- **模块级空态**：`ovChartEmpty(name)` 判 null/空数组，图表位换成 `no_data` 文案，不再画空坐标系。
- **数值语义**：KPI 标量 null → `—`（队列、Token、成功率、p95、引擎数与仓库数）。
- **断点**：1440 / 1280 / 960 / 640 四档收敛 KPI 栅格、图表栅格、worker 卡片栅格、
  大 Tab 与筛选行，替代纯 `auto-fit`。

## 4. 缓存版本锚点（机械义务）

改 `ObservabilityView.vue` 同时触发两条棘轮：

- `tests/api/test_frontend_bundle_source_ratchet.py`：chunk `observability-view.js` 的
  页面键与源指纹（`FROZEN` 与 `SHIPPED` 同抬）。
- `tests/api/test_frontend_cache_version_ratchet.py`：`all-views.css` 的
  （版本, 源指纹）配对与 `FROZEN['index.html']['all-views.css']`。

## 5. 测试 seam

- 数据面 seam = `build_overview(user, repo, range)` 的返回体；用真实出口断言
  `degraded` 段名与 null 语义（不打桩内部结构）。
- 契约 seam = 视图文件里 `ovKpis.*` 的消费点与接口字段集合互查（双向）。
- 路由 seam = `GET /api/obs/overview` 的 500 契约（依赖覆盖注入登录用户）。
- dashboard seam = `get_ops_overview(repo, user)` 的返回体（monkeypatch runtime 域原语）。