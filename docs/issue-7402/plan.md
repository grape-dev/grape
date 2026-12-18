# Issue #7402 — 方案设计

## 落点

| 文件 | 改动 |
|---|---|
| `src/domains/mgmt/routes/repos.py` | `create_new_repo` 的建仓调用收敛到 `_create_repo_via_provider`；新增同段常量与判据/映射/预检/日志助手 |
| `src/domains/mgmt/routes/_vcs_error_map.py` | 只读复用（`map_upstream_error` / `upstream_status_code` / `upstream_retry_after` / `upstream_error_message`） |
| `src/domains/mgmt/user/repo_manager.py`、`vcs/*` | 不改 |
| `tests/mgmt/test_issue_7402_repo_create_failure.py` | 新增 |

## 结构

```
create_new_repo
├─ _assert_owner_visible(...)                      既有：owner 越权拦截
├─ _precheck_repo_create_duplicate(...)            新增：同名预检 → 409 / 降级
└─ _create_repo_via_provider(...)                  新增：建仓薄入口（唯一失败出口）
   ├─ _repo_create_failure_kind(...)               新增：rate_limited / timeout / connect / other
   ├─ _log_repo_create_failure(...)                新增：结构化 ERROR（原文脱敏）
   ├─ _repo_create_sleep / _repo_create_retry_delay 新增：有界退避（可注入，测试不真实等待）
   ├─ _repo_create_timeout_detail()                新增：504 不确定态
   └─ _map_repo_create_failure(...)                新增：map_upstream_error + 409 补 error_code
```

## 关键判据

- **重试边界（建仓非幂等）**：只重试 `rate_limited` 与 `connect`。超时先于连接判定——
  `requests` 的 `ConnectTimeout` 同时继承 `ConnectionError` 与 `Timeout`，先判连接会把
  「可能已受理」当成「请求未发出」。上游只要回了 HTTP 状态码，就不进文本判据（报文里的
  `timeout` 字样不能把 5xx 变成 504）。
- **状态码来源**：`UpstreamAPIError.status_code`（GitCode）优先；GitLab 把异常吞成 err-dict，
  只能靠 `failed (N)` / `HTTP N` 双正则从文本取；取不到按 0 处理 = 不确定态。
- **409 的 `error_code`**：共享映射的 409 分支只带 `code`/`message`，本单在其上补
  `error_code=REPO_ALREADY_EXISTS`（重新构造异常，不改共享映射），与预检命中同构。
- **预检成本 vs 收益**：多一次只读上游调用（个人空间还需一次 `verify_token` 取登录名）。
  只读失败一律降级——查不了存在性不等于不能建仓；把预检做成闸门会给建仓凭空加一条失败路径。
- **日志脱敏**：一律 `upstream_error_message()`，不用 `str(exc)`：query_token 平台的上游 URL
  带 `access_token`，原样落库等于把凭据写进 Loki。

## 幂等说明（为什么 5xx / 超时不自动重试）

上游 5xx 与超时都可能已经落库。自动重试会让一次用户操作产生两个仓库，且第二个仓库的
webhook/托管绑定与用户预期不一致。因此按「结果不确定」返回（502 / 504 + `retry_hint`），
由调用方先查同名仓库再决定；同名预检正是这条重试动作的幂等闸门——命中直接 409，
并把「首次其实已创建」写进 `message`/`retry_hint`。

## 测试 seam

`create_new_repo`（路由处理函数）为唯一 seam：断言返回值 / `HTTPException` / 上游
`create_repo` 调用次数 / 注入的 sleep 序列 / `repos.log` 的 ERROR 行。provider 与
`VcsApiClient` 均为替身，不触真实上游。