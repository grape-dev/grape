# Issue #5291 Spec：拒绝日志聚合 + ops 错误日志按指纹分组

## 目标

单任务紧循环重试产生的 `runtime task access denied` 不再把 dashboard ops 错误日志的
可见窗口占满：同类拒绝在窗口内折叠成「首条原文 + 收尾计数」，其它告警在同一窗口内
保持可见；拒绝取证能力（task / credential / reason / 计数）不丢失。

## 现状

- `src/domains/runtime/task_access.py::_deny()` 每次拒绝无条件 `log.warning(...)`，
  拒绝率与日志行数 1:1。观测证据：`task=t_0cd6ebb90144 credential_id=1000709
  reason=cross_runtime` 以 21–75 条/秒持续 6 分钟，四次独立采样 `ops error logs
  --limit 300` 均为 300/300 全是同一条消息。
- `grape_runtime_task_access_denied_total{reason}` 只累加计数，不约束日志量，
  因此指标侧一直正常、日志侧洪泛。
- `/api/dashboard/ops/error-logs` 从日志尾部倒序取数、凑满 `limit` 即停。单条消息
  洪泛时，窗口内所有其他消息（如 `ENGINE_BACKEND_DEGRADED`）在返回前就被挤出窗口，
  面板读到的「无告警」实际是「被挤掉」。
- 同形态在 #2936 修复（任务级 404 → 终态）之后仍复发（2026-12-03 采样 1522/2000
  条为同一消息），说明调用方退避不是本次可闭环的部分；服务端日志聚合是必须落的一层。

## 期望行为

1. `_deny()` 的 WARNING 按 `(task_id, credential_id, reason)` 在固定窗口（60s，
   `time.monotonic()`，不受墙钟跳变影响）内聚合：窗内首条保留原文（字段不变），
   其后只累加计数；窗口翻转、单键计数达阈值（1000）、缓存淘汰时补一条
   `runtime task access denied (aggregated): … count=N window=60s first=… last=…`。
2. 状态是有界字典（上限 1024 键，按最近触达淘汰，淘汰时补该键收尾聚合行）——
   键含请求方可控的 task_id，不封顶会随任务量放大。
3. `_inc_denied(reason)` 的调用点与语义不变：指标按拒绝次数逐次递增，不按日志行数。
4. `/api/dashboard/ops/error-logs` 把消息相同（指纹相同）的条目合并成一行：保留最新
   样例、`count`、组内最早/最晚时间；深读因子让被洪泛挡在窗口外的其它消息仍能返回。
5. 响应结构向后兼容：原有字段不变，组条目新增 `count` / `first_ts` / `last_ts`，
   外框新增 `raw_count`（未折叠的原始条数）。

## 范围外

- 不改变 `/api/runtime/tasks/{task_id}/env` 的任务归属校验语义（#4422 fail-closed 保持）。
- 不收敛 worker 侧的重试退避/终止（#2936 已覆盖任务级 404 终态路径；剩余调用方行为
  需要 worker 侧独立证据与回归，不在本单）。
- 不改 `_deny_user_access` / 会话读取拒绝两条独立日志路径（拒绝原因与键形状不同，
  本次洪泛不来自它们）。

## 验收标准

- [ ] 同一 `(task, credential, reason)` 一分钟内被拒 100 次 → 输出 1 条原文 WARNING，
      指标计数 100
- [ ] 窗口翻转后补 1 条聚合行，含 `count` / `window` / `first` / `last`，取证字段齐全
- [ ] 不同键互不折叠；稀疏拒绝（每窗 1 次）不产生重复聚合行
- [ ] 聚合状态有界：键数 ≤ 1024，淘汰键补收尾行
- [ ] 300 条窗口内，洪泛条目折叠为 1 行（带 count），挤在窗口外的其它告警可见
- [ ] 现有 #4422 / #2936 相关断言全绿