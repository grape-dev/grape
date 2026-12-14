# Issue #6818 — 方案设计

## 改动点

单一改动点：`src/domains/insight/routes/dashboard.py` `get_ops_overview`
的引擎健康分取值。

```python
_hd = get_health_score(rid, allow_compute=False)
```

- 读档成功：与现状同构，透出 health_score / consecutive_failures /
  heartbeat_alive。
- 读档无记录 / #6808 读档抛错（allow_compute=False → 返回 None）：
  `health_score` 置 None，前端沿用既有空值占位（现状 except 分支已允许
  health_score=None，前端非新面）。
- 异常：维持现状 except 置 None（口径不回退）。

runtime 侧零代码改动：`allow_compute` 参数、后台 scorer（`_refresh_all_loop`
60s 周期 + `record_task_completion` 终态触发）、`_persist_score` 短锁 upsert
均为存量能力，本 Issue 只是把 insight 读路径从「现算落表」切到「读现值」。

## 测试 seam（公开接口）

- `get_ops_overview(user)` 响应 `runtimes.list[].health_score`——用户可见
  行为。
- `runtime/public.get_health_score` —— monkeypatch spy 断言调用带
  `allow_compute=False`（读写分离契约）。
- `health_scorer._refresh_all_loop` —— 后台 scorer 逐引擎
  `_compute_and_persist` 覆盖。

## 风险与对策

- 无档引擎分数显示为空 → 与现状 except 路径一致的前端空值占位；#6808 合入
  补列后后台 scorer 周期落档自动恢复数值（60s 一轮）。
- `_task_events` 复用 `get_ops_overview`，同一改动点同时覆盖
  obs_events / ops overview 两条 GET 读路径。
