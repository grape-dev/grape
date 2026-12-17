# Issue #6936 实现方案（读侧 since/until 时区归一）

Spec 已定稿于 Issue 评论 210493936（勿重复生成）；本文只记录实现侧决策。

## 落点

- 新增 `src/domains/insight/observability/time_window.py`：读侧时间窗口归一单一 helper。
  - `resolve_window(since, until)` → `(since_utc|None, until_utc|None)`。
  - 归一主体复用 `src.kernel.time_utils.normalize_event_time`（带偏移 → UTC；无偏移按 backend 语义）。
  - 相对时长（`1h`/`30m`/`7d`/`45s`）→ `now - 时长`（收口 #5039，不再当字面串下推 SQL）。
  - 无法解析 → `InvalidTimeRange`（ValueError 子类），路由层转 400。
- `logs.py::query()` 与 `plugin_audit.py::query()` 入口统一走 `resolve_window`；响应新增
  `since`/`until` 键（生效 UTC 值，未传为 null）——空结果可自证过滤是否正确。
- `routes/observability.py` 的 `obs_logs` / `obs_plugin_calls` 捕获 `InvalidTimeRange` → 400。

## 边界

- 无表结构变更/无迁移/无 DDL；纯读侧修复。
- 不跨域 import runtime 的 `parse_dt`（epoch float 语义，违反边界）。
- 写侧（logs.py ingest / plugin_audit `_norm_ts`）已归一，不动。

## 测试 seam

公开接口：`lg.query(...)` / `pa.query(...)`（组合筛选行为）+ `GET /api/obs/*` 路由（400 契约）。
新用例 `tests/insight/test_issue_6936_time_window.py`：
同刻 +08:00 与 Z 写法 total/items 一致；-05:00/无偏移/Z 等价；相对时间；非法 → 400；
total:0 回传生效窗口与 scoped_repos；plugin-calls 回归。
