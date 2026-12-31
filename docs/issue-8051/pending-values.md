# Issue #8051 待决策数值（pending-values）

登记来源：PR #5257 第2轮架构守护 v3（B2 Gate 6 数值证据五源闸门 Critical）——
`CREDENTIAL_REJECT_REASON_MAX_CHARS`、`_CREDENTIAL_RETRY_MAX_ATTEMPTS_DEFAULT`、
`_CREDENTIAL_RESET_POLL_DEFAULT` 原以 `<undecided>` 备注却仍作为最终数值默认值运行，
不符合「待决策值不得写成最终值」的规则。按 PR #5228 / PR #5206 B2 整改口径，
代码不再写任何无源数值默认值：未配置（或非法配置）对应环境变量时不启用该行为
（fail-closed），保留可配置入口；取得实测数据后回填本表并移除 `<undecided>` 占位。

## 待决策数值

| 环境变量 / 常量 | 位置 | 未配置时行为 | 状态 | 需要的测量依据 |
|---|---|---|---|---|
| `GRAPE_CREDENTIAL_REJECT_REASON_MAX_CHARS` | `src/domains/runtime/public/__init__.py` (`_credential_reject_reason_max_chars`) | `None`：不截断 `credential_reject_reason`，保留完整原因文本 | `<undecided: 缺 credential_reject_reason 字段消费方展示长度约束>` | 消费方展示宽度与 `credential_reject_reason` 文本长度分布 |
| `RUNTIME_CREDENTIAL_RETRY_MAX_ATTEMPTS` | `src/domains/runtime/engine/agent.py` (`_credential_retry_limit`) | `0`：不重试（单次注册尝试，fail-closed） | `<undecided: 缺网关 403 持续时长分布与恢复容忍度业务要求>` | 网关 403 持续时长分布与业务可接受恢复等待 |
| `RUNTIME_CREDENTIAL_RESET_POLL_SECONDS` | `src/domains/runtime/engine/agent.py` (`_credential_reset_poll_interval`) | `None`：单次 `whoami` 检查，仍被阻断则 fail-closed 退出，不无限轮询 | `<undecided: 缺管理端重置到 worker 恢复的时延容忍度测量/要求>` | 管理端重置到 worker 恢复的时延分布与容忍上限 |

## 待测量项

- `credential_reject_reason` 实际文本长度分布与展示/存储字段宽度约束。
- 网关 HTTP 403 在凭据正常时的持续时长分布、恢复概率与可接受重试等待。
- 管理端凭据状态重置后 worker `whoami` 恢复的端到端时延分布。

在测量回填前，上述环境变量未配置即维持 fail-closed 语义，不落任何未验证数值。