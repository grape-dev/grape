# Plan: Issue #5407 实施设计

> Target Branch: arch-weekly-11-yaw | 开发分支: feat/issue-5407

## 变更文件清单

| 文件 | 类型 | 内容 |
|------|------|------|
| `src/kernel/repo_rename.py` | 新增 | 仓库 id 主键的旧名→新名映射缓存（TTL + 容量上限 + 线程安全） |
| `src/kernel/upstream_http.py` | 修改 | `_FollowOnceRedirect`：301/302/307/308 原样重放、仅同源、仅一次；303 写请求不重放（RFC 7231 §6.4.4）；`strip_credentials` 二道防线 |
| `src/domains/mgmt/user/repo_manager.py` | 修改 | `_github_req_with_headers` 走统一入口；落点解析规范 `owner/repo`；3xx 可操作错误 |
| `src/domains/runtime/agents/executor.py` | 修改 | `REPO_*` 注入前按改名缓存取规范名并回写 |
| `src/domains/runtime/routes/webhook.py` | 修改 | `repository` + `action=renamed` 主动刷新（先 `migrate_repo_key`，成功后写缓存） |
| `tests/runtime/test_issue_5407_repo_rename_redirect.py` | 新增 | 全部验收场景用例 |

## 分步实现（每步一个原子提交）

### 1. `src/kernel/repo_rename.py`（映射缓存）
- `remember_rename(provider, repo_id, old_full_name, new_full_name, source="")`：
  双向写 `(provider, old_lower) → (new_full, repo_id)` 与 `(provider, repo_id) → new_full`。
- `canonical_full_name(provider, full_name)`：旧名 → 新名（未知返空串，不只返原名——调用方据此判断「确有映射」）。
- `full_name_for_id(provider, repo_id)`：id → 新名。
- `canonical_repo_key(provider, repo_key)`：`github:old/repo` → `github:new/repo`（无映射返空串）。
- TTL `GRAPE_REPO_RENAME_TTL_SECONDS`（默认 86400）、容量上限 2000、`threading.Lock`、`reset()` 测试 seam。
- kernel 层只 import `src.kernel.repo_key`（零 domains 依赖，满足 check-arch R1）。

### 2. `src/kernel/upstream_http.py`（收口层跟随一次）
- `_REDIRECT_CODES = (301, 302, 303, 307, 308)`、`_CREDENTIAL_HEADERS`；303 的写请求在 `redirect_request` 直接返回 `None`（不重放写操作）。
- `_origin(url)`/`same_origin(a, b)`：scheme + host + 默认端口归一（http 80 / https 443）。
- `strip_credentials(headers, cross_origin=True)`：异域剔除 `Authorization`/`PRIVATE-TOKEN`/`Cookie`。
- `_FollowOnceRedirect(HTTPRedirectHandler)`：
  - `max_repeats = max_redirections = 1`；
  - `redirect_request` 在 hop 标记已为 1、非目标码、跨域时返回 `None`（→ 由 urllib 抛 `HTTPError`）；
  - 否则构造同 method/同 data/同请求头的新 `Request`，打 `_grape_redirect_hops=1` 标记；
  - 异域**不跟随**（Out of Scope），`strip_credentials` 用于「跟随路径的凭据不外带」断言。
- `open_with_policy`：`follow=True` 时装 `_FollowOnceRedirect`，`False` 装既有 `_NoRedirect`。
- 新增 `is_redirect_code(code)` / `location_of(headers)` 供调用方出可操作错误。

### 3. `src/domains/mgmt/user/repo_manager.py`（307/308 重放 + 落点解析）
- `_github_req_with_headers` 改用 `open_with_policy`（保留 `_Req` 打桩兼容：假请求无 `full_url` 时入口回落 `urlopen`）。
- 成功后 `resp.geturl() != 请求 url` → `_remember_github_rename(...)`：
  - `_full_name_from_api_url`：`/repos/{owner}/{repo}` → 新名；
  - `_repo_id_from_url`：`/repositories/{id}` → id（查缓存，miss 则 `GET /repositories/{id}` 回查 `full_name`，且以 `_resolve_rename=False` 防递归）；
  - `remember_rename("github", id, old_full, new_full)`。
- `HTTPError` 且 `is_redirect_code`：抛 `UpstreamAPIError(method, url, code, 可操作文案)`，文案含「仓库可能已改名」+ `Location` 落点（不含 token）。
- `_github_req` 透传 `_resolve_rename` 私有参数。

### 4. `src/domains/runtime/agents/executor.py`（REPO_* 规范名）
- 新增 `_canonicalize_repo_identity_env(env, repo_key="")`：
  - 取 `REPO_FULL_NAME`（缺失回退 repo_key）→ `canonical_full_name`；
  - 命中映射 → 回写 `REPO_FULL_NAME`/`REPO_OWNER`/`REPO_NAME`（同源派生，日志只打变量名与新值，不打 token）；
  - **不改写 `REPO_KEY`**：凭据/登记按平台主键查找，登记行未迁移前改写会让 bot 凭据落空（webhook 迁移负责落库刷新）。
- `_fill_repo_identity_env` 开头调用它（即使三元组已齐也要走一次——改名后值「齐但旧」）。

### 5. `src/domains/runtime/routes/webhook.py`（改名主动刷新）
- `_is_repo_rename_event(event_header, payload)`：`repository` 头（或 `repo`/`project`）+ `action=renamed`。
- `_handle_repo_renamed(payload, provider)`：
  - 新名取 `repository.full_name`；旧名取 `changes.repository.name.from`（owner 变更时拼
    `changes.repository.owner.from`），缺失不猜；
  - `migrate_repo_key(old_repo_key, new_owner, new_repo)` 刷新托管登记（失败记 `rename_refresh_failed`，事件仍入库）；
  - **迁移成功后**才 `remember_rename(provider, repository.id, old, new)`（避免新名注入与旧登记并存）。
- 三处 `_is_repo_delete_event` 判定点之后紧邻加改名判定（gitcode / github / 通用 provider）。

## 测试计划（`tests/runtime/test_issue_5407_repo_rename_redirect.py`）

| T-ID | 覆盖 |
|------|------|
| T1 | 同源 307 POST：跟随一次，method/body/头保留，Authorization 仍在（同源带 token） |
| T2 | 仅跟随一次：连续 307 第二次不跟随 → `HTTPError`（防循环） |
| T3 | 跨域 307：不跟随；`strip_credentials` 剔除 Authorization（token 不外带异域） |
| T4 | GitLab 方言回归：`policy_for` 仍返回 `follow=False`，`_NoRedirect` 语义不变 |
| T5 | 301/302 POST 也是原样重放（不降级 GET、不丢 body） |
| T5b | 303 的 POST/PUT/PATCH/DELETE 不重放（落点零请求，`HTTPError` 303 上抛） |
| T5c | 303 的 GET 按原方法跟随（无 body） |
| T5d | 308 POST 重放（Python ≥3.11 才派发到 `redirect_request`） |
| T5e | 307 PATCH 重放（method/body 不变） |
| T6 | repo_manager：`/repos/old/repo/issues/1/comments` 307 → `/repositories/{id}/…`，落点 id 回查得新名 → 旧名→新名入缓存，请求成功返回 |
| T7 | repo_manager：Location 形如 `/repos/new/repo/…` → 直接解析新名入缓存 |
| T8 | 无 Location 的 3xx → `UpstreamAPIError` 文案含「仓库可能已改名」，`str()` 不含 `HTTP Error 307` |
| T9 | 跨域 Location → 不跟随 + 可操作错误 |
| T10 | executor：缓存命中后 REPO_FULL_NAME/OWNER/NAME 为新名，REPO_KEY 不变 |
| T11 | webhook：`action=renamed` 识别 + 旧名/新名入缓存（迁移打桩，不触库） |