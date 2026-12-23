# created_by 过滤与 COUNT 查询接口基准压测（A3/A4）— evidence-v2

- 环境：本地 `.venv`，httpx ASGI 传输（`ASGITransport(app)`，进程内直连，不走网络端口/TLS/代理），sqlite `data/test_sessions.db`，模拟数据，不触生产/远端。
- 数据集：`gitcode:perf/loop-scenes`，2000 个场景，其中 250 个 `created_by=perf_scene_user`，每场景 1 个技能节点（`code-review`），`page_size=20`；使用该账号真实 Web JWT（`create_access_token`）请求；脚本结束后清理本次种子数据。
- 阈值=业务要求 Issue #2403：A3 ≥ 50 tps，A4 p95 < 200ms。
- 复现：`.\.venv\Scripts\python.exe evidence-v2\scene_with_pipeline_perf.py --n 200 --tps 50 --seconds 20`，原始结果见 `evidence-v2/scene_with_pipeline_perf.json`。

## 口径探针（先校验查询语义，再计时）

| 请求 | HTTP | total | 配对计数 | 返回页条数 |
|---|---|---|---|---|
| `GET /api/scenes/with-pipeline?repo=perf/loop-scenes&page=1&page_size=20` | 200 | 2000 | `mine_total=250` | 20 |
| 同上 + `created_by=perf_scene_user` | 200 | 250 | `all_total=2000` | 20 |

- 全仓模式与个人模式各自每请求执行 2 次 COUNT（自身作用域 total + 另一作用域配对计数），且列表查询与 COUNT 共用 `created_by` 精确过滤条件。
- 场景表在 sqlite 仅有主键/唯一索引及 `idx_market_scene_id`，`repo_key`/`created_by` 过滤在 2000 行规模下为全表扫描，已包含在以下测量中。

## 延迟基准与压测结果

| 模式 | 序列 | 请求数 | 达成 tps | p95 (ms) | mean (ms) | p50 (ms) | p99 (ms) | max (ms) | 错误数 | A3(≥50tps) | A4(<200ms) | 结论 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 全仓（不传 created_by） | 串行基准 | 200 | 62.8 | 21.28 | 15.93 | 15.41 | 24.41 | 25.63 | 0 | PASS | PASS | 达标 |
| 个人（created_by=mine） | 串行基准 | 200 | 72.7 | 16.32 | 13.75 | 13.29 | 16.91 | 17.11 | 0 | PASS | PASS | 达标 |
| 全仓（不传 created_by） | 固定 50tps 持续 20s | 1000 | 50.0 | 48.84 | 14.99 | 9.16 | 181.07 | 301.67 | 0 | PASS | PASS | 达标 |
| 个人（created_by=mine） | 固定 50tps 持续 20s | 1000 | 50.0 | 51.75 | 17.69 | 13.84 | 61.03 | 73.38 | 0 | PASS | PASS | 达标 |

## 备注

- 串行基准：同一客户端顺序 `await` 200 次，单次耗时 = 单请求从发出到响应完成；tps = 200 / 总耗时。
- 压测：按固定 50tps 到达间隔排程 20s（1000 请求），开放环；延迟从计划到达时刻起算，包含排队等待；达成 tps = 1000 / 实际完成总耗时。两种作用域均 0 错误、平均达成 50.0tps。
- 全仓压测 p95 48.84ms 达标，尾部存在单个 301.67ms 尖峰（p99 181.07ms），未触及 A4 p95 口径。
- 数据集每场景 1 个技能节点，使列表页固定开销聚焦于场景列表 + `created_by` 过滤 + COUNT；列表页仍执行现有节点展示补全逻辑，节点数增多会线性增加该部分成本，不在本次过滤/COUNT 口径内。
- 本地 sqlite 单文件、单进程 ASGI 传输，数字不含真实网络与部署并发开销；2000 场景已覆盖当前无显式索引下两次 COUNT 与过滤扫描的成本，规模继续显著增长时建议按 `repo_key`/`created_by` 评估索引。