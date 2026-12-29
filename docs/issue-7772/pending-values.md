# Issue #7772 — Pending values / decisions

登记补充：PR #5257 第2轮架构守护 v3（B2 Critical）——下列两项已登记为待决策，
但仍作为最终数值默认值（2 / 0.5s）运行，不符合「待决策值不得写成最终值」规则。
现按 PR #5228 / PR #5206 B2 口径，取得实测前不写任何数值默认值：未配置或非法配置
对应环境变量时重试次数=0（单次预检、不刷新重试）、退避=0.0s（不 sleep），即不启用
未验证的刷新重试行为；取得实测后回填本表并移除 `<undecided>` 占位。

| Item | Current default | Pending decision / needed measurement | Owner / next step |
|---|---|---|---|
| `SESSION_TOKEN_PREFLIGHT_RETRIES` (`RUNTIME_SESSION_TOKEN_PREFLIGHT_RETRIES`, `src/domains/runtime/engine/acp_bootstrap.py`) | 未配置=0（不重试，单次预检） | `<undecided: 缺任务令牌同步恢复时延分布与 ACP 启动可接受时延预算测量>`；实测 `/env` 恢复时延分布并确认重试次数与启动延迟预算后回填。 | Observe session-token preflight warning/retry logs for one release cycle. |
| `SESSION_TOKEN_PREFLIGHT_BACKOFF_SECONDS` (`RUNTIME_SESSION_TOKEN_PREFLIGHT_BACKOFF_SECONDS`, `src/domains/runtime/engine/acp_bootstrap.py`) | 未配置=0.0s（不 sleep） | `<undecided: 缺瞬态恢复时延分布与 ACP 启动可接受等待预算测量>`；与重试次数成对定值并保持总等待有界。 | Same observation and load evidence as retries. |
