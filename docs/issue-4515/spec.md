# Issue #4515 — worker 并发上限按内存推导

## 目标
worker 并发上限不再固定 20：安装/启动时按宿主机 `MemTotal` 推导默认值，cgroup
`MemoryMax` 兜底，worker 注册上报真实并发值供调度侧使用，并补节点级内存/抓取预警。

## 现状
- 并发上限与宿主机内存无关：`deploy/systemd/grape-worker-server.service`、
  `scripts/install-worker.sh` / `install-worker.ps1` 生成的 `runtime.env` 都取固定 20。
- `src/domains/runtime/engine/agent.py`、`direct_executor.py` 缺省 20。
- `agent_runtimes.max_concurrent` 建表默认 20，注册链路不接收 worker 上报值。
- 7.4G 无 swap 节点并发 8 即 OOM，并拖死同机 node_exporter（up=0 最长 23 分钟）。

## 范围
- 安装脚本按 `MemTotal` 推导 `runtime.env` 的并发；`RUNTIME_MAX_CONCURRENT_TASKS`
  环境变量与安装后写入的 `RUNTIME_MAX_CONCURRENT_SOURCE=explicit` 标记优先，旧安装器
  写死的 20 视为旧默认并在重装/自动升级时重推。
- worker 启动并发走同一推导；静态 systemd unit 不再固定取值。
- 安装器生成的 runtime-agent unit 带百分比 cgroup 上限（`MemoryHigh=70%` /
  `MemoryMax=75%`），内存压力止于业务 cgroup。
- worker 注册载荷携带每个引擎的 `max_concurrent`，服务端落 `agent_runtimes`；
  云引擎（provider 派生）与 `source=manual` 不被覆盖。
- 读取层保留 20 回落：未上报的历史行按旧默认参与调度，已上报行以上报值为准。
- 新增节点 `MemAvailable<5%` 与 node_exporter 抓取 ≥10s 的两条预警。

## 不做
- 节点扩容 / swap。
- 单任务引擎 RSS 优化。
- 历史 OOM 事故单的关闭处置。
- 非 root 安装（`nohup` 分支）与 Windows worker 的 cgroup 兜底：两者都没有可用的
  systemd cgroup，并发上限仍按内存推导，但 `systemctl show -p MemoryMax` 验收只对
  root + systemd 形态成立。

## 验收
- 8G 以内节点默认并发 ≤ `MemTotal_GB // 1.5`；存量节点重装/自动升级后同样成立；
  `systemctl show runtime-agent -p MemoryMax` 非 infinity。
- `agent_runtimes.max_concurrent` 等于 worker 上报值；人工设置（source=manual）不被覆盖；
  云引擎容量不被本机推导值改写。
- 现有测试通过，新增推导、升级路径、注册落库与部署配置测试并登记进 CI。