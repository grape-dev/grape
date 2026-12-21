# Issue #6758 — Codex 探活固定 30 秒误判可正常执行任务的模型（Spec 摘要）

> 权威 Spec 见 Issue #6758 评论 209879599（Issue Agent 发布，评级 ready，目标分支 `dev-zj`）。
> 本文件只记录本次实现落地的规格摘要与代码落点，避免与 Issue 评论双份维护时漂移。

## 缺陷

`src/domains/runtime/engine/probe_dispatch.py` 的 CLI 深探使用固定 `_PROBE_TIMEOUT = 30`，
超时即报 `fail (30.0s)`。对 Codex 官方环境这类响应较慢但可正常执行任务的模型，真实探活
需要 115.9s；原 30 秒上限提前截断，把可用模型误判为不可用。同一环境已通过 Grape 使用
`image_gen.imagegen` 真实生成并校验 PNG。

## 修复

- `_PROBE_TIMEOUT` 不再写死：预算来源优先级 `RUNTIME_PROBE_TIMEOUT_<ENGINE>` >
  descriptor `probe.timeout` > 缺省 30s，统一 clamp 到 `[5s, 600s]`；新增数值按五源
  登记在 `probe_dispatch.py` 常量注释（5/600 为护栏边界，180 为实测 115.9s 下界）。
- Codex descriptor 声明 `probe.timeout = 180`；其余引擎缺省 30s 不变。该字段只作用于
  `cli_run` 分支。
- cli_run 探活结果携带实际生效超时 `budget`、配置预算 `configured_budget` 与耗时
  `latency`；失败附加 `reason`：`startup` / `auth` / `network` / `model_timeout`
  （超时即模型响应慢），附带 `budget_exhausted` / `acp_error` / `cli_error` 兜底。
- 失败分类按结构化信号判定：退出码 401/403 或带边界的 `\b401\b`/`\b403\b` 归 `auth`；
  CLI 自报 `timed out`/`timeout` 归 `model_timeout`；`OSError` 按 `ENOENT/EACCES/ENOEXEC`
  归 `startup`；文本匹配只在无结构化信号时兜底。
- `reason` 落库并可查询：注册式迁移给 `agent_runtimes` 补 `probe_reason`，心跳消费写入，
  看板 `runtimes.list[].probe_reason` 下发——失败原因对运维可见，不必读被截断的错误串。
- 超时错误文本改为 `timeout (budget=Xs, elapsed=Ys): model response exceeded budget`。
- 保留真实模型探测，不以版本号或伪造 OK 替代。

## 验收标准（沿用 Issue）

- [x] `_PROBE_TIMEOUT` 不再写死 30s：按引擎可配置、带上下界。
- [x] Codex 引擎默认 180s，其他引擎默认行为不变。
- [x] 探活报告含实际预算与耗时，失败原因可区分（启动/鉴权/网络/模型响应慢）且可查询。
- [x] 原误判场景（响应 >30s 的可用模型，如 115.9s ok）探活返回 ok。
- [x] 保留真实模型探测；现有测试通过，新增预算边界测试并登记 CI 入口。

## 范围外

- 探活间隔调整（`RUNTIME_PROBE_INTERVAL`，用户侧配置）。
- #6716 ACP 分级探活整体收敛项。
- 引擎 wrapper 安装路径类问题（#6728）。