# Issue #4450 需求文档（Spec）

> [P2][缺陷] 建单前置查重把上游 403 折叠成 502「查重失败」并硬阻断建单：24h 4 次 502、GitCode 403 66 次，未复用 _vcs_error_map

## 1. 问题现象（生产实测，2026-11-26 09:00–10:00 CST）

`POST /api/issues/{owner}/{repo}`（统一建单入口 `create_task_via_issue`）的前置查重是硬闸门：

- 上游 GitCode 返回**非 401** 错误（实测 403 `403 Forbidden - Unauthorized access`）时，整条链路折叠成 **502**，建单一次都不尝试；
- 响应体回吐上游原文前 200 字（含 `error_code/error_message/trace_id`），违反 #383/#395/#4169「上游原文只落服务端日志」约定；
- 调用方按 502 语义重试只会放大无效请求（实测 30s 后重试仍 502）；
- 同一函数的建单调用分支对 403/422/401 已分流，**只有查重段没有**；`_vcs_error_map`（#4169）已抽共享口径但查重未复用；
- 同构缺陷在 onboarding 建单 `create_standard_task`：403 也硬说成「Bot Token 可能失效」（误报），与主入口的沉默 502 相反。

24h 量级：建单 502 4 次、上游 GitCode 403 66 次——只要 403 落在建单查重链路上就复现同一 502。

## 2. 根因

`src/domains/runtime/issues_center.py` 建单前查重的异常分支判据只有 `is_auth_error_exc(==401)`：

| 当前分支 | 行为 |
|---|---|
| 401 + 用户 token | 刷新重试 → 401 + `reauth_required`（保持） |
| 401 + bot token | 401 + `TOKEN_REJECTED_UPSTREAM`（消息回吐上游原文） |
| **其余全部**（403/429/超时/上游 5xx） | **502 + `查重失败: {上游原文[:200]}`** |

GitCode 的「凭据无权/非成员」恰好用 **403** 表达 → 最常见的凭据失效永远进不了 401 分支，只会得到 502。

## 3. 需求（修复方向）

1. **查重异常按上游状态码分流**（复用 `token_error.extract_http_status_from_exc` + `HTTP NNN` 兜底口径，与 `_vcs_error_map` 一致但避免 runtime 域直接 import mgmt 路由模块）：
   - 401 → 维持既有用户/bot 两套文案与刷新链路（#3427 契约不变）；
   - 403 → `403 + TOKEN_PERMISSION_INSUFFICIENT +「Token 权限不足或非成员」+ trace_id`；
   - 429 → `429 + Retry-After`（可重试提示）；
   - 无码（超时/网络）与上游 5xx → **降级建单**：一次退避重试后仍失败 → `dedup_skipped=true` 继续建单 + 后台补查重（补查重确认重复 → 自动关单并回链原单）；
   - 其它 4xx（如 404）→ 语义化短提示（404=仓库不存在或无权访问），不猜归因。
2. **响应体不复述上游原文**：只留脱敏短提示 + 服务端 `trace_id`；上游原文只落服务端 `log.warning`。
3. **两处口径统一**：`create_task_via_issue`（API 建单）与 `create_standard_task`（onboarding 建单）共用同一分流与降级语义。
4. **可观测**：新增指标 `grape_issue_create_dedup_failed_total{code=401|403|429|4xx|5xx|nocode}`（Grafana 可查询）+ `deploy/alerts.yml` 阈值告警（>N/h）。

## 4. 验收标准（Issue 原文四项）

- **A1** 用无该仓读权限的 bot token 建单：返回 **403** +「Token 权限不足或非成员」+ trace_id，不再 502；服务端日志保留上游原文。
- **A2** 注入上游超时/502：建单走降级（`dedup_skipped=true`）或返回 503 + trace_id，不再 502 阻断。
- **A3** `issue_create_dedup_failed{code}` 指标可在 Grafana 查询，>N/h 触发告警。
- **A4** 回归：同标题 open Issue 已存在时仍返回 409「任务已存在（Issue #N）」。

## 5. 范围与不变量

- 401 用户/bot 两套既有流程（含刷新重试、`reauth_required`、GitHub 无 OAuth 链路）**行为不变**；
- 查重探针有界参数（`DEDUP_UPSTREAM_TIMEOUT=8`、`DEDUP_FALLBACK_MAX_PAGES=3`）不变；
- 查重仍是同步 IO → 一律 `asyncio.to_thread` 卸载（#3349 静态守卫不得回归）；
- #343/#344「查重失败不放行导致重复建单」的兜底语义由「降级 + 后台补查重 + 确认重复自动关单」承担，其它错误（401/403/429/404）仍硬拦。
