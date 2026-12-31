# Issue #8538 — Numeric basis (B2)

#8538 的容错改动涉及若干带默认值的数值参数。本表按五源口径逐项登记：只有 Issue
原文明确写出的上限/次数标为「显式需求约束」；Issue 未给幅度但需求方已明确要求默认
启用的调优值，按「需求方公开留痕确认 + 既有基线/回归用例覆盖」登记默认值与依据。
需求方 2026-12-30 在 PR #5370 评论（comment id 215583626）留痕回复「留痕确认 15s
（放宽自 ≤10s）及上述默认值」，覆盖 WAF 重试总预算 15s 与探针退避 500ms、业务探针
短负缓存 5s、WAF 重试等待 4s 四项。

| 常量 / 参数 | 默认 | Env 覆写 | 来源 | 依据 |
|---|---|---|---|---|
| `_PROBE_MAX_ATTEMPTS_CAP` | 3 次尝试（= 2 次重试） | `CLOUD_WORKER_SANDBOX_PROBE_ATTEMPTS`（1..3 封顶） | 显式需求约束（Issue #8538 §0「单类最多 2 次」、§A「增加 2 次短退避重试」、验收「至少重试 2 次」） | 3 次尝试 = 首次 + 2 次重试 |
| `_EGRESS_PROBE_BUDGET_DEFAULT` | 15s | `CLOUD_WORKER_SANDBOX_PROBE_BUDGET`（>15 封顶 15，<=0 回落默认） | 显式需求约束（Issue #8538 §0/§A「总预算 ≤15 秒」）+ PR #5370 评论 215583626 留痕确认 + 需求方复核修正 | 所有候选共享同一份 15s 探测预算（`_EgressProbeBudget` 只累计实际探测耗时），建箱准备（`_sync_prepare`）耗时不计入，避免建箱 10–30s 后预算已耗尽导致 attempts=0；全部候选逐个尝试，候选累计探测耗时耗尽即 fail-closed 输出 `budget_exhausted`；单次 curl `-m` 取 `int(remaining)` 不再 `+1`，等待超时均按剩余预算封顶 |
| `_PROBE_BACKOFF_DEFAULT_MS` | 500ms | `CLOUD_WORKER_SANDBOX_PROBE_BACKOFF_MS`（整数 ms，<0 回落默认；等待量受剩余预算封顶） | 需求方 2026-12-30 在 PR #5370 评论（comment id 215583626）留痕确认默认启用（0 = 能力未做）+ 既有基线（#7391 记录原硬编码 500ms 短退避） | Issue 要求「短退避」「退避加抖动」；500ms 起始指数退避（3 次尝试总等待 1.5s，full-jitter 期望 0.75s）远小于 15s 共享预算；每次等待在 `[0, min(指数退避, 剩余预算)]` 内做 full-jitter 随机抖动 |
| `_BUSINESS_PROBE_SHORT_NEGATIVE_TTL` | 5.0s | `GRAPE_BUSINESS_API_PROBE_SHORT_NEGATIVE_TTL`（秒，>0 生效） | 需求方 2026-12-30 在 PR #5370 评论（comment id 215583626）留痕确认默认启用（0 = 能力未做）+ 既有回归用例覆盖 5s | Issue 要求「负缓存 TTL 缩短」；5s 相对默认长 TTL 60s 缩短 12×，可吸收重复探测又避免长时间陈旧；只对非超时失败写短负缓存，失败详情仍落 `_business_probe_last_detail`（带 TTL/容量淘汰） |
| `CLOUDWAF_RETRY_MAX` / `CLOUDWAF_RETRY_BUDGET_SECONDS` | 2 次重试 / 15s（wrapper 与执行器共享同一 15s） | 无（进程内硬上限） | 需求方 2026-12-30 在 PR #5370 评论（comment id 215583626）留痕确认 15s（放宽自 ≤10s，原 Issue #8538 §G 写 ≤10s，防流控等待需更大余量） | 仅无写操作证据时平台重派 1 次；wrapper 在 WAF 终态回传 `waf_retry_elapsed_ms`，执行器用 15s 减去该已耗时后再分配重试预算，跨层不叠加超 15s；执行器按剩余任务总预算（`max_exec_seconds` 扣除已耗时，不引入额外余量常量）封顶，剩余预算即使 <1s/为负也无条件封顶（`_cap_max_exec_by_remaining_budget` 至少取 1s），wrapper 同样按 `GRAPE_TASK_TIMEOUT` 剩余封顶，保证不越过平台超时杀进程/沙箱的期限 |
| WAF 重试等待 `CLOUDWAF_RETRY_SLEEP_SECONDS` | 4.0s（每次等待在 `[cap/2, cap]`，`cap=min(4s, 剩余预算)`） | `CLOUDWAF_RETRY_SLEEP_SECONDS`（秒，>0 生效，受剩余预算封顶） | 需求方 2026-12-30 在 PR #5370 评论（comment id 215583626）留痕确认默认启用并调大（0 = 能力未做；1s 太小防不住持续流控） | 每次等待有下限（equal jitter `[2s,4s]`，不再从 0 随机抽到近 0s 立即再撞流控）；2 次重试期望等待 6s、最多 8s，15s 预算留 ≥7s 给实际请求；重试受 2 次与 15s 预算约束，单次执行超时按剩余预算封顶，且不越过平台看门狗超时期限；执行器识别 wrapper 已完成 `attempts>=3` 时不再叠加内层重试 |
| `_CLOUDWAF_RETRY_MIN_REMAINING_SECONDS` / `CLOUDWAF_RETRY_MIN_REMAINING_SECONDS` | 派生 `budget / (max + 1)`（15s / 3 = 5s） | 无（进程内硬上限） | 派生值：仅由显式需求约束 2 次重试 + 15s 共享预算推导（`CLOUDWAF_RETRY_BUDGET_SECONDS / (CLOUDWAF_RETRY_MAX + 1)`），无独立魔数；执行器与 wrapper 同源（parity 用例锁定） | 剩余预算不足一次重试的均等份预算切片时不再发起新一轮重试，避免发出必然被截断的请求；移除原无来源的看门狗余量 2.0s 与最小余量 0.05s 常量，剩余平台总预算直接封顶（不再预留额外固定余量） |
| wrapper 心跳间隔默认/上下限 | 30s / [10s, 120s] | `RUNTIME_HEARTBEAT_INTERVAL` | 既有基线 `src/domains/runtime/engine/timeout_policy.py`（30/10/120s） | wrapper 内联同值，与统一超时策略一致 |
| `_CLOUD_SILENT_TIMEOUT_DEFAULT` | 600s | `AGENT_SILENT_WINDOW` / 策略档位 | 显式需求约束（Issue #8538 §B「默认 `AGENT_SILENT_WINDOW=600s`，受 `max_exec_seconds` 约束」） | 移除既有 300s 硬编码 |
| `_CLOUD_SILENT_HEARTBEAT_DEFAULT` / `extend_cap` | 30s / 取 `timeout_policy.resolve_policy`（受 `max_exec_seconds` 约束） | 既有 env | 沿用既有 `timeout_policy.derive_heartbeat_interval` / `resolve_policy` | 非新增策略值；每次延长授予 `min(_SILENT_TIMEOUT, cap-total)` 并同步推进静默基准，累计静默上限严格为 `window + extend_cap` |

已删除的无来源魔数：`_EGRESS_PROBE_BUDGET_MIN/MAX/EDGE`、`_EGRESS_PROBE_SLEEP_MIN`、
`_PROBE_BACKOFF_CAP_MS`、`_EGRESS_PROBE_WAIT_GRACE_SECONDS`、每尝试 `max(1.0, budget/attempts)`
下限、`CLOUDWAF_RETRY_MIN_REMAINING_SECONDS/SLEEP_CAP_SECONDS/SLEEP_DIVISOR`。探针单次
`-m` 默认与 `--connect-timeout 8` 沿用 dev 既有值，并被 15s 共享预算封顶。

## Verification
- 出网探针：`tests/runtime/test_sandbox_server_candidates.py`、`tests/runtime/test_issue_8538_cloud_sandbox_resilience.py`。
- 静默超时/无进度：`tests/runtime/test_issue_8538_silent_timeout.py`、`tests/runtime/test_issue_6094_cloud_silent_timeout.py`。
- CloudWAF 418：`tests/runtime/test_issue_8538_llm_waf.py`。
- 业务 API 探针负缓存：`tests/kernel/test_issue_6536_business_api_probe_metrics.py`（默认 5s 生效，用例不再依赖显式配置）。
- 跨层 15s 预算：wrapper 在 WAF 终态 done 里回传 `waf_retry_elapsed_ms`，执行器用 `15s − wrapper 已耗时` 再分配重试；剩余预算阈值是派生值 `CLOUDWAF_RETRY_BUDGET_SECONDS / (CLOUDWAF_RETRY_MAX + 1)`（两处共用，同源 parity 用例锁定 `tests/runtime/test_issue_8538_llm_waf.py::test_wrapper_cloudwaf_retry_limits_parity_with_executor`），不再使用无来源的固定余量数字。
- 剩余总预算 <1s 或为负：`_cap_max_exec_by_remaining_budget` 无条件封顶（`max(1, min(max_exec, int(remaining)))`），不会回退到封顶前的大值；有 0.5s/负数/0/100.9/字符串边界用例。
- 探针脱敏：`_probe_redact_text` 在 URL 替换后再屏蔽私网 IP、内部域名（`.local/.internal/.svc/.cluster.local/.lan/.localdomain/.home.arpa`）与 curl 错误中的裸主机名，headers 输出尾巴不再泄露内网地址；有 `test_egress_probe_redacts_private_ip_and_internal_host_in_curl_output` 用例。
- 静默存活：`acp_wrapper`（hermes PTY 路径）补发同形状 heartbeat；`_PtyExecHandleAdapter.poll()` 暴露底层 poll/exit_code，无法判断时 `poll_authoritative=False`，`_cloud_handle_alive` 兜底改 false（退回 `_hb_active`），不再默认 True。
- 沙箱 last_error：最终 `state="killed"` 与 setup killed 上报均带脱敏 `error=`（`_sandbox_status_error_summary` 保留 error_code/silent_timeout/no_progress/WAF 摘要）。
- CodeArts 路径：`codearts_wrapper.py` 传入 `waf_result` 并接入与 opencode 相同的重试/错误码；WAF 规则两份实现已注释锁定同源及 parity 用例。
- 待决策台账：`docs/issue-8538/pending-values.md`；dev 既有台账 `docs/issue-7391/pending-values.md` 已同步。