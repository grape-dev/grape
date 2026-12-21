# Issue #7402 — `POST /api/repos/create` 偶发秒级 502 且无上游归因

> 基线分支：`dev-liufei` | 类型：bug / P2（可用性 + 可观测） | Spec 来源：Issue #7402 评论「[issue agent] 📋 Spec Document」

## Objective

建仓失败目前在路由里被折成一个 502「创建仓库失败: {e}」：服务端除 access log 的 `status=502`
之外没有任何 error 级日志，4xx / 409 重名 / 429 限流 / 5xx / 超时全部落在同一个响应形态上，
调用方只能盲重试——而建仓非幂等，盲重试会把「其实已建仓」变成第二个仓库。

本改动让同一条失败路径具备三件事：**可归因**（一条结构化 ERROR 落 Loki，含 provider/owner/name/
异常类型/upstream_status/attempt/duration_ms，trace_id 由 formatter 注入）、**可分类**（4xx 同码透传、
409 重名、403 权限、429、5xx、超时各自 `error_code` + `retryable`）、**可安全重试**（只对可判定
「上游未受理」的 429 与连接未建立做有界退避，5xx/超时按不确定态返回）。

## Scope

### In Scope

- `create_new_repo` 两处失败分支（异常、`repo_info["error"]`）收敛到同一导出出口。
- 结构化 ERROR 日志（成功补一条 info 带 duration_ms，便于对比「快失败 vs 正常 5.5-6.8s」）。
- 错误分类复用 `routes/_vcs_error_map.map_upstream_error`（#3922 写路径单点映射），
  `error_code` 前缀统一 `UPSTREAM_REPO_CREATE_*`。
- 429 与连接未建立的有界退避（≤2 次重试）；5xx 与超时不重试。
- 建仓前同名预检：命中 → 409 且不进建仓/托管链路；预检自身失败降级继续。

### Out of Scope

- 读路径 502 归因（#6673 已闭环）、分支创建 502（#3922 已闭环）、其余 502 端点不随本单扩散。
- 不改上游 provider 实现（`repo_manager.py` / `vcs/*`），不改 `_vcs_error_map.py`。
- 不承诺 502 现象归零：新日志落库后按 `error_code` 做第二轮定因。
- 无 Schema 变更、无迁移、无新表/列/索引。

## 契约（对外可见的行为变化）

| 上游事实 | HTTP | `error_code` | `retryable` |
|---|---|---|---|
| 其余 4xx（400/405/422…） | 同码透传 | `UPSTREAM_REPO_CREATE_<code>` | false（408/429 除外） |
| 同名已存在（409/422 或文本命中） | 409 | `REPO_ALREADY_EXISTS` | false |
| 401/403 凭据无建仓权限 | 403 | `TOKEN_PERMISSION_INSUFFICIENT` | false |
| 404 | 404 | — | — |
| 429 限流（重试耗尽后） | 429 | `UPSTREAM_REPO_CREATE_429` | true |
| 5xx / 连接未建立（重试耗尽后） | 502 | `UPSTREAM_REPO_CREATE[_<code>]` | true |
| 超时 | 504 | `UPSTREAM_REPO_CREATE_TIMEOUT_UNCERTAIN` | true |

`detail.code` / `detail.message` 保留原字段；`error_code` / `retryable` / `upstream` / `retry_hint`
为增量字段。前端建仓入口只消费 `detail.message`（`shell/js/api.js`），无按状态码分叉的建仓分支；
仓库内无其它 `POST /api/repos/create` 消费方（`templates.py` 手写同语义但走自己的端口）。

## Acceptance

- [x] 失败输出一条结构化 ERROR：provider/owner/name/path/异常类型/upstream_status/attempt/duration_ms。
- [x] 日志原文经 `upstream_error_message()` 脱敏，不含 `access_token=`/`Bearer ` 明文。
- [x] 异常分支与 err-dict 分支同出口，`error_code` 前缀统一 `UPSTREAM_REPO_CREATE_*`。
- [x] 429 / 连接未建立最多 3 次调用（1+2）；5xx / 超时 1 次。
- [x] 同名预检命中时建仓 0 次并返回 409；预检异常降级继续建仓。
- [x] 既有测试全绿；新增用例只 mock provider，不触真实上游。