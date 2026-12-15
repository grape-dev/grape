# Spec: Issue #6006 — 会话内 VCS(git-repo) 全部端点 403，且错误不含失败层信息

> 来源：user feedback #24312（workspace repo `<workspace-id>/<repo>`）| 交付基线：arch-weekly-11-yaw

## Objective

恢复 worker 会话内 `git-repo`(VCS) 子系统的鉴权链路：同一会话内全部 `git-repo` 端点
（repo/tree/pulls/issues/comments）此前统一 403，而平台端点正常；同时让 403 带结构化
失败层，能在 VCS 代理 / token 解析 / 仓库作用域之间归因并自助恢复。

- 用户：所有在 worker 会话内调用 `grape git-repo ...` 的 Agent（vod / qa / coding）。
- 价值：解除会话内读仓、发布评论的阻塞；下一次同类故障可直接定位。
- 成功标准：会话内 `git-repo` 组正常鉴权；鉴权失败时返回体含 `failure_layer`
  （`vcs_proxy` / `token_resolve` / `repo_scope`）与可执行 `recovery`，不再出现无归因裸报文。

## Scope

### In Scope

- `_repo_token` 的 agent 身份解析：路径 B（`managed_repos.host_user_id` 非空的用户私仓，
  如 `gcw_*` OAuth 登录名下的仓库）不得回落到全局 bot 身份。
- 403 失败层结构化：git-repo 透传端点 + 会话作用域拒绝 + 接管治理拒绝 + git 代理。
- 回归用例：路径 B 取用户凭据、403 失败层可区分、既有 403 契约不回归。

### Out of Scope

- 上游平台账号/仓库授权本身的修复（若平台侧未把机器人账号加入成员，仍按 `recovery` 指引处理）。
- vod/qa runbook 的降级口径补充（配套，非本仓主责）。
- git 写通道 `git-credential` 换券链（#5980 已独立收口）。

## Root Cause（复现归因，本仓代码内可证）

`gcw_*` 是 GitCode OAuth 自动生成的用户登录名 → 该仓库是**路径 B**（用户自己的私仓）。

1. `src/api/git_repo_api.py::_repo_token()._bot()` 先调用
   `token_service.get_bot_identity_token(rk)`；该函数用 `RepoBotToken/GlobalBotToken(bypass_path_b=True)`
   旁路路径 B 守卫（Issue #89 为「回帖挂机器人账号」引入）。
2. 路径 B 仓库**没有仓库级 bot 行**时，旁路解析落到**全局 bot PAT**——全局 bot 不是该用户私仓成员。
3. 于是该会话内 `git-repo` 全组端点都用这张无权限 PAT 打上游，GitCode 统一返回
   `UN_KNOW 403 Forbidden - Unauthorized access`；而平台端点不经过 VCS token 链，正常返回。
4. 403 在 `_vcs_req` 只落 `error_code=TOKEN_PERMISSION_INSUFFICIENT`（#4351 契约），没有失败层，
   调用方无法判断该换 token、该改作用域还是该查代理。

既有契约（`tests/api/test_issue_3713_dual_entry_credential.py:117`）已写明：
**path-B + 无 rc 行 → 回落归属者，绝不落全局 bot**。`_repo_token` 的回帖旁路违反了它。

## Technical Approach

1. `src/kernel/token_resolver.py::get_bot_identity_token`：路径 B 只尝试仓库级 bot 行（`rc`），
   不再回落 `GlobalBotToken`；路径判定异常 fail-open（保持历史行为），不猜。
2. `src/kernel/credential_errors.py`：新增失败层值域与纯函数归因
   （`classify_failure_layer` / `auth_failure_recovery` / `auth_failure_fields`），
   作为 git-repo / git-proxy 共用单一出口，不新增模块级环。
3. `src/api/git_repo_api.py`：
   - `_vcs_req` 的 401/403 分支追加 `failure_layer` / `recovery`，并把裸上游报文改写为
     `[<layer>] <原文>；<recovery>`（error_code 与状态码语义不变，#4351/#4992 契约保持）；
   - `_deny_takeover_mutations`、`_repo_token` 的 403/424/502 出口补失败层（`repo_scope` / `token_resolve`）；
   - `session_repo_scope._deny_detail` 补 `failure_layer=repo_scope`。
4. `src/api/git_proxy.py`：非归档 401/403 透传时**不改 body**（git smart-HTTP 客户端需要原文），
   仅在响应头追加 `x-grape-failure-layer`，保证协议兼容又可归因。
5. 用例：新增 `tests/api/test_issue_6006_vcs_403_failure_layer.py` 与
   `tests/kernel/test_issue_6006_bot_identity_path_b.py`。

### 关键设计决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 路径 B 回帖身份 | 继续旁路全局 bot / 只认仓库级 rc 行 | 只认仓库级 rc 行 | 全局 bot 非用户私仓成员，旁路即全端点 403；rc 行由人为该仓登记，成员关系有据 |
| 无 rc 行的路径 B | 全局 bot / 归属者 PAT | 归属者 PAT（执行链语义） | 与 #3713 守卫 4 一致；回帖归属者化是唯一可用凭据下的已知降级 |
| 失败层表达 | 新增 `failure_layer` 字段 / 仅日志 | 新增字段 + 原文加层前缀 | 调用方可编程归因；纯增量不破坏既有 error_code 消费方 |
| git 代理 403 | 改写 body / 只加响应头 | 只加响应头 | smart-HTTP 客户端依赖上游原文；头信息足以定位 |

## Affected Modules

| 模块 | 改动类型 | 说明 |
|------|---------|------|
| `src/api/git_repo_api.py` | 修改 | `_repo_token` 身份优先级、401/403 失败层、作用域拒绝 |
| `src/kernel/token_resolver.py` | 修改 | 回帖身份不再对路径 B 回落全局 bot |
| `src/kernel/credential_errors.py` | 修改 | 失败层值域 + 归因/恢复文案纯函数 |
| `src/api/session_repo_scope.py` | 修改 | 作用域拒绝 detail 补失败层 |
| `src/api/git_proxy.py` | 修改 | 401/403 透传响应头失败层 |

## Acceptance Criteria

- [ ] 路径 B（无仓库级 bot 行）的 `_repo_token` 返回归属者 PAT，绝不返回全局 bot；
      路径 B + 有 rc 行仍优先 rc bot（#89 回帖身份在可为之处不回归）。
- [ ] `_vcs_req` 的 401/403 detail 含 `failure_layer` ∈ {vcs_proxy, token_resolve, repo_scope}
      与 `recovery`；裸 `UN_KNOW 403` 文案被层前缀归因；`error_code`/状态码语义不变。
- [ ] 会话作用域与接管治理拒绝带 `failure_layer=repo_scope`。
- [ ] 404 等非鉴权失败零变化；git 代理非归档 403 body 原样。
- [ ] 现有相关测试全绿，新增用例覆盖上述分支。

## Risks & Mitigations

| Risk | Impact | Mitigation |
|------|--------|------------|
| 路径 B 回帖从 bot 变回归属者 | Med | 仅「无仓库级 bot 行」的路径 B；rc 行在场仍用 bot 身份；在 PR/评论登记语义变更 |
| 失败层分类器文案漂移 | Low | 纯函数 + 用例锁三档；未命中回落 `token_resolve` |
| 401/403 message 前缀影响既有断言 | Low | 只做前缀/后缀追加，保留原文子串（#4351/#4992 用例回归） |