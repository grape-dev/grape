# Spec: Issue #7535 — GSB → insight 事件通道可用性与可观测性

## 目标

`grape-mgmt` → `service=insight` 的 GSB 调用在 1 小时内出现 134 次传输失败：insight 四实例全部
`ReadTimeout`，本地回退候选 `127.0.0.1:38084` 恒 `ConnectError`；自检 `aggregate_runtime_stats`
失败只落 WARNING，既不进指标也不进告警，`/health` 也看不到。目标是让这条通道恢复可用、
让「全候选不可达」变成可被指标/告警/健康视图看见的状态，且单次业务调用的最坏时延不随候选数放大。

用户：依赖 insight 聚合与大盘口径的运维与平台使用者。

## 现状（基线 dev-liufei 实测）

- `GsbClient._candidates()` 无条件把 `127.0.0.1:<port>` 追加到候选表末尾。四进程部署下 insight
  不在本机监听时，每个请求都以一次 `ConnectError` 结束轮转。
- `_request()` 对每个候选使用同一个完整超时（默认 10s），候选 N 个时单次业务调用最坏放大 N 倍。
- `selftest.run_selftest_once()` 失败仅 `log.warning`；无指标、无连续失败轮数、不参与任何视图。
- insight `routes/internal.py` 的 `async def` 端点直接执行同步 DB 服务，把事件循环挡在 DB 锁上。

## 验收标准

- `127.0.0.1:<port>` 在有 env/注册表候选且本机端口不可达时不再进入轮转；
- `ConnectError`/`ConnectTimeout` 候选立即摘除，TTL 内后续调用不再对它发起请求；
- N 个候选全读超时时，单次幂等调用总耗时 ≤ 总预算，单候选耗时 ≤ 单候选上限；
- 服务级熔断 open / 半开 / 闭合行为正确，既有非幂等写歧义语义不变；
- 候选全失败只输出一条事件级日志，含全部候选与各自错误类型；
- `gsb_selftest_failures_total{service,method}` 随失败递增，连续失败轮数进指标与 `/health`，
  连续 2 轮失败命中 `deploy/alerts.yml` 的告警规则；
- insight `/internal/*` 的同步 DB 调用不在事件循环执行；
- 现有测试通过，新增测试覆盖上述行为。

## 不在范围

- `grape_t_plugin_call_logs` 缺表（沿用 #6817，本 Issue 不新增 DDL/迁移）；
- 新增 Grafana 面板；
- 改造服务发现/注册表语义。