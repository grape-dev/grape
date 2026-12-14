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
  descriptor `probe.timeout` > 缺省 30s，统一 clamp 到 `[5s, 600s]`。
- Codex descriptor 声明 `probe.timeout = 180`；其余引擎缺省 30s 不变。
- cli_run 探活结果携带实际预算 `budget` 与耗时 `latency`；失败附加 `reason`：
  `startup` / `auth` / `network` / `model_timeout`（超时即模型响应慢），附带
  `budget_exhausted` / `cli_error` 兜底。
- 超时错误文本改为 `timeout (budget=Xs, elapsed=Ys): model response exceeded budget`。
- 保留真实模型探测，不以版本号或伪造 OK 替代。

## 验收标准（沿用 Issue）

- [ ] `_PROBE_TIMEOUT` 不再写死 30s：按引擎可配置、带上下界。
- [ ] Codex 引擎默认 180s，其他引擎默认行为不变。
- [ ] 探活报告含实际预算与耗时，失败原因可区分（启动/鉴权/网络/模型响应慢）。
- [ ] 原误判场景（响应 >30s 的可用模型，如 115.9s ok）探活返回 ok。
- [ ] 保留真实模型探测；现有测试通过，新增预算边界测试。

## 范围外

- 探活间隔调整（`RUNTIME_PROBE_INTERVAL`，用户侧配置）。
- #6716 ACP 分级探活整体收敛项。
- 引擎 wrapper 安装路径类问题（#6728）。