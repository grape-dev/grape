# Issue #4515 — 方案设计

## 并发公式
`max(1, min(20, MemTotal_bytes // 1.5GiB))`。单任务引擎实测约 0.6GiB，1.5GiB 一个槽留
余量；上限 20 避免大内存节点把压力集中到单 worker。内存未知按上限 20（避免误压大节点）。

## 改动点
| 位置 | 改动 |
|---|---|
| `src/domains/runtime/engine/concurrency.py` | 新增推导/本机内存/显式覆盖解析，单一实现 |
| `src/domains/runtime/engine/agent.py` | 启动并发走解析；注册载荷每个引擎带 `max_concurrent` |
| `src/domains/runtime/engine/direct_executor.py` | 线程池默认并发走同一解析 |
| `src/domains/runtime/routes/runtime.py` | 注册落库上报值；仅本地引擎；`source=manual` 不覆盖 |
| `src/domains/mgmt/user/db.py` | 读取不再 `or 20` |
| `scripts/install-worker.sh` / `install-worker.ps1` | `runtime.env` 按内存推导，显式值优先 |
| `deploy/alerts.yml` | 新增 `MemAvailable<5%` 与 scrape ≥10s 两条预警 |

## 关键取舍
- **注册而非心跳承载**：注册周期性地重复上报，心跳不带引擎列表；不新增心跳字段。
- **云引擎不写上报值**：云并发由 provider 容量派生（既有 `apply_cloud_max_concurrent`）。
- **人工优先**：`max_concurrent_source=manual` 时后续注册不覆盖，保留管理员显式配置。
- **数据库默认 20 保留**：兼容未升级 worker 的旧行为（灰度期内回落旧默认）。

## 测试
- 推导公式边界（1G/7.4G/16G/32G/非法/显式覆盖）。
- 注册落库：本地上报值写入；manual 来源不被覆盖。
- 部署配置断言：安装脚本按内存推导、alerts 两条预警存在。