# Issue #4515 — 方案设计

## 并发公式
`max(1, min(20, MemTotal_bytes // 1.5GiB))`。单任务引擎实测约 0.6GiB，1.5GiB 一个槽留
余量；上限 20 避免大内存节点把压力集中到单 worker。内存未知按上限 20（避免误压大节点）。

## 改动点
| 位置 | 改动 |
|---|---|
| `src/domains/runtime/engine/concurrency.py` | 推导/本机内存/显式覆盖解析，Python 侧单一实现 |
| `src/domains/runtime/engine/agent.py` | 启动并发走解析；注册载荷每个引擎带 `max_concurrent` |
| `src/domains/runtime/engine/direct_executor.py` | 线程池默认并发走同一解析 |
| `src/domains/runtime/routes/runtime.py` | 注册落库上报值；云引擎与 `source=manual` 不覆盖 |
| `src/domains/mgmt/user/db.py` | 读取保留 20 回落（灰度期内未上报行仍按旧默认） |
| `scripts/install-worker.sh` / `install-worker.ps1` | `runtime.env` 按内存推导 + `RUNTIME_MAX_CONCURRENT_SOURCE` 标记 |
| `deploy/systemd/grape-worker-server.service` | 去掉固定的 `RUNTIME_MAX_CONCURRENT_TASKS=20`，交回推导 |
| 安装器生成的 runtime-agent unit | `MemoryAccounting=yes` / `MemoryHigh=70%` / `MemoryMax=75%` |
| `deploy/alerts.yml` | 新增 `MemAvailable<5%` 与 scrape ≥10s 两条预警 |

## 关键取舍
- **显式覆盖只认运维的显式动作**：`RUNTIME_MAX_CONCURRENT_TASKS` 环境变量，或旧
  `runtime.env` 中标记 `explicit` / 值不等于旧安装器默认 20 的项。旧安装器写死的 20
  是旧默认而非运维选择，重装与自动升级按宿主机内存重推——否则 7.4G 存量节点装上
  本版本仍是 20，Issue 现场的 OOM 不变。安装完成后在 `runtime.env` 写
  `RUNTIME_MAX_CONCURRENT_SOURCE=explicit|derived`，后续安装按标记判断，无需再猜。
- **自动升级不带并发值**：运行中的 worker 已把 `runtime.env` 的旧值载入 `os.environ`，
  传给安装器会被当成显式覆盖；升级入口摘掉该变量，推导只由安装器读取的旧文件语义决定。
- **cgroup 上限用百分比**：固定值在小内存节点上可能大于 `MemTotal`，等于没有约束；
  百分比随宿主机内存伸缩（7.4G 节点 `MemoryMax≈5.5G`）。
- **注册而非心跳承载**：注册周期性地重复上报，心跳不带引擎列表；不新增心跳字段。
- **云引擎不写上报值**：云并发由 provider 容量派生（`apply_cloud_max_concurrent`）；
  未升级/降级注册不带 `runtime_info` 时，历史行已落 provider 或 `runtime_type=cloud`
  的同样不写——本机推导值不得改写 provider 派生的容量。
- **人工优先（fail-closed）**：`max_concurrent_source=manual` 时后续注册不覆盖；
  来源列读不出来时本轮不写，不把「读失败」当「非 manual」。
- **引擎行承载全局预算**：`max_concurrent` 是 worker 的全局认领预算，同 worker 的多个
  本机引擎行带同一个值；实际并发由 worker 认领闸门按全局预算截断，引擎行用于服务端
  挑选未满引擎，不是可叠加的份额。
- **数据库默认 20 保留**：兼容未升级 worker 的旧行为（灰度期内回落旧默认）。

## 测试
- 推导公式边界（1G/7.4G/8G/16G/32G/非法/显式覆盖），空值场景钉住具体推导值。
- 安装器推导段按生产脚本执行：7.4G→4、8G→5、内存未知→20；旧文件 20 被重推、
  `explicit` 标记与手工改过的非默认值被保留、环境变量优先。shell 段在 pytest 里跑，
  ps1 段（`Resolve-WorkerMaxConcurrent`，按 `mc-derive-ps1` 标记抽取）在 windows-smoke
  job 实跑同一组场景。
- 升级路径：升级子进程 env 不得携带 worker 继承的并发值（否则安装器当成显式覆盖）。
- 安装器/引擎模块的槽宽与上限同值（漂移即红）；安装器 unit 必带百分比 cgroup 上限；
  静态 unit 不再固定并发。
- 注册落库：本地上报值写入；manual 来源不被覆盖；云引擎（`runtime_type=cloud`）与已由
  provider 托管的存量行不被本机推导值改写。
- 三个 pytest 文件登记进 `.github/workflows/lint.yml`，ps1 行为脚本挂在
  `.github/workflows/windows-smoke.yml`，合入后回归在 CI 变红。