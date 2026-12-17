# Issue #4515 — worker 并发上限按内存推导

## 目标
worker 并发上限不再固定 20：安装/启动时按宿主机 `MemTotal` 推导默认值，cgroup
`MemoryMax` 兜底，worker 注册上报真实并发值供调度侧使用，并补节点级内存/抓取预警。

## 现状
- `deploy/systemd/grape-worker-server.service` 写死 `RUNTIME_MAX_CONCURRENT_TASKS=20`；
  `scripts/install-worker.sh` / `install-worker.ps1` 生成的 `runtime.env` 同样写死 20。
- `src/domains/runtime/engine/agent.py`、`direct_executor.py` 缺省 20。
- `agent_runtimes.max_concurrent` 建表默认 20，注册链路不接收 worker 上报值。
- 7.4G 无 swap 节点并发 8 即 OOM，并拖死同机 node_exporter（up=0 最长 23 分钟）。

## 范围
- 安装脚本 / worker 启动推导默认并发，`RUNTIME_MAX_CONCURRENT_TASKS` 显式覆盖优先。
- worker 注册载荷携带每个引擎的 `max_concurrent`，服务端落 `agent_runtimes`。
- 读取层不再无条件回落 20。
- 新增节点 `MemAvailable<5%` 与 node_exporter 抓取 ≥10s 的两条预警。

## 不做
- 节点扩容 / swap。
- 单任务引擎 RSS 优化。
- 历史 OOM 事故单的关闭处置。

## 验收
- 8G 以内节点默认并发 ≤ `MemTotal_GB // 1.5`；`MemoryMax` 非 infinity。
- `agent_runtimes.max_concurrent` 等于 worker 上报值；人工设置（source=manual）不被覆盖。
- 现有测试通过，新增推导与注册落库测试。