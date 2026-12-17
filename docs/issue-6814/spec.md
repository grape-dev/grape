# Spec: Issue #6814 — caller 级 issue 读永久 403 的退避、指标与分型

需求权威版本以 Issue #6814 评论 210122133（目标基线 weekly-mys）为准，本文只记录本分支的落地契约。

## Objective
个人仓/跨组织仓 issue 详情读恒 403 被固定节拍无限重试（24h 4,561 条、窗口内 0 成功），
让 caller 级永久失败可观测、可处置、可收敛，消除静默空转与上游配额消耗。

## Scope

### In Scope
1. 调用方对**凭据域**永久失败（401/403/422）按 `(repo_key, operation)` 退避 1 小时；同键只告警一次；读到 200 清退避。资源级 404/410 不建仓库级退避，保持既有每 issue 语义。
2. `note_caller_error` 增聚合指标 `grape_issue_read_caller_fail_total{repo_key,status_code,operation}` + 一次性归属人提示（换 provider / 补协作者 / token 类型不支持）。
3. `_repo_token` 会话级 token 凭据类型 403 补稳定 `error_code`，与上游 403 的 `error_code + failure_layer` 组合可判别；HTTP 仍 403。

### Out of Scope
- 改 403/404 对外状态码；把 caller 错误写入仓库级台账（#3759 口径保持）。
- 平台侧替调用方决定重试节拍。
- 第三方 Go 客户端（`include_consistency=true`）改造，归属待运维确认（pending）。

## Acceptance Criteria
- [ ] 同一 `(repo_key, operation)` 凭据域永久失败（401/403/422）在 1h 退避内 0 上游请求；恢复 200 清退避；404/410 不建仓库级退避（每 issue 语义不变）。
- [ ] 指标可按 `(repo_key, status_code, operation)` 聚合，operation 抹掉 issue 号数字段。
- [ ] 同键首次告警输出一次归属人提示，窗口滚动不重复。
- [ ] `_repo_token` 凭据类型 403 带 `SESSION_CREDENTIAL_TYPE_UNSUPPORTED` + `vcs_proxy`，与 `TOKEN_PERMISSION_INSUFFICIENT` + `token_resolve` 不同。
- [ ] 既有 403/404 契约、#6026 账号安全码、#6045 `repo_archived` 码不被覆盖；现有测试通过。

## 附属联动
- 指标采集/告警口径 → 数据与测试运维域（label 集、Grafana 面板、同键每小时 ≤1 次告警窗口）。
- 403 `detail` 对外字段契约 → 开放能力域（`error_code + failure_layer` 组合判别表）。