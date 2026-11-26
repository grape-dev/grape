# Spec — Issue #4091：A2A 跨仓派发目标仓解析不再回退 bot 账号，失败必须可回读

## Objective

A2A 跨仓派发解析目标仓库时，`repo_key` 只能来自**已注册仓库**（`managed_repos`）或调用方显式给出的
provider 前缀键；未注册即 fail-fast 并携带结构化错误码；上游 404 落事件终态，不再被
`defer to downstream` 吞成「已交给下游」。

成功标准：任一次跨仓派发要么成功送达，要么在 `events` 表留下带
`error_code` / `repo_key` / `resolution_source` 的 `failed` 终态记录；日志里不再出现
`defaulting to '<provider>:<account>/<repo>'` 这种把账号名改写为仓库属主的兜底。

## 现状（生产证据，2026-11-24 02:00–03:00 CST）

1. 一次跨仓派发把 owner 解析成 `grape_dev_bot`，5 个候选键（裸键 + `gitcode:`/`gitee:`/`github:`/`gitlab:`
   前缀）全部不在 `managed_repos`，日志仍输出 `A2A repo resolution fallback: ... defaulting to
   'gitcode:grape_dev_bot/grape-skills'`（`src/domains/runtime/a2a_repo_scope.py`）。
2. 该键继续被用于读上游 → `GET /api/v5/repos/grape_dev_bot/grape-skills/issues/4797` 404 `Project not found`。
3. 鉴权层 `_authorize_a2a` 对「无 bot token、无匹配会话 token」的仓库走
   `defer to downstream` 分支并**返回放行**（`src/domains/runtime/routes/webhook.py`）——未认证调用方
   就此被放行，事件一旦创建，后续派发失败没有任何可回读记录。
4. `managed_repos` 存在性查询异常时 `except` 后 `_repo_unregistered` 保持 `False`（fail-open），
   等价于「查不到也当已注册」。

## 方案

### 1. 解析单点：`RepoKeyResolution` 不再提供默认键

- 新增 `ResolutionError`（`code` / `repository` / `repo_key` / `attempted_keys` / `resolution_source`）。
- `RepoKeyResolution.resolve()` 的输出增加 `resolution_source`：
  - `explicit`：`repository` 已带 provider 前缀（调用方显式参数，与 Spec 的 `caller_param` 同义）；
  - `managed_repos`：裸 `owner/repo` 的候选键命中已注册仓库；
  - `""`：未命中的解析失败（`resolved=False`）。
- `defaulting to ...` 文案删除，改为 `failure_warning()`：一条包含
  `code` / `attempted_keys` / `resolution_source` 的结构化告警，且**不再返回可用于派发的键**。
- `resolve_a2a_repo_key()` 只返回「已注册」的键；未命中返回空串（探活用的猜键走
  `RepoKeyResolution.probe_key`，明示「仅供可达性探测，禁止派发」）。

### 2. 未注册 fail-fast + 事件终态

- `POST /api/a2a` 的 `_repo_unregistered` 分支：只有可达性探测（`_a2a_repo_fallback_check`）返回
  `ok`（正向证据）才幂等补录并继续；`not_found` / `no_permission` / `no_token` / `unsupported` /
  `unreachable` 一律落**事件终态 failed**（`error_code` / `repo_key` / `attempted_keys` /
  `resolution_source`）并同步 400 返回同一批字段（`seq` 可回查）。
- `managed_repos` 查询异常不再 fail-open：标记 `A2A_MANAGED_LOOKUP_FAILED` 并同样走「需正向证据」分支。

### 3. 不吞 404：删除 `defer to downstream` 放行

- `_authorize_a2a` 的「仓库未托管且无匹配/信任域会话 token」分支由「放行交给下游」改为
  403 + `error_code=A2A_TARGET_NOT_MANAGED`：`defer to downstream` 的语义是「已交付」，
  未经下游确认不得使用。
- 放行口径按「仓库是否已托管」区分（`_a2a_repo_known`，唯一判据 `managed_repos`）：
  已托管但没有可解析 bot token 的仓库（用户 token 托管形态）保持「交给下游 token 策略链」，
  行为不变；未托管仓库一律 fail-fast。`managed_repos` 读口异常按未托管处理（fail-closed）。
- 可达性探测（唯一允许对被拒键发起上游请求的地方）与派发解耦：探测结果 `not_found` →
  `A2A_UPSTREAM_NOT_FOUND`，`no_permission` → `A2A_UPSTREAM_FORBIDDEN`，网络异常 → `A2A_UPSTREAM_UNREACHABLE`。

### 4. 出站前 owner/repo 硬校验

- `kernel.repo_key.outbound_repo_key_error()`：非空、`provider` 在平台前缀集内、`owner`/`repo` 两段齐全、
  无空白、`owner` 不是 bot 账号名（`managed_repos.bot_username` + 全局 bot 名单）。
- `a2a_repo_scope.outbound_target_error()` 供路由侧复用；派发前命中即终止并落终态，
  保证 `grape_dev_bot` 之类账号名不再出现在出站仓库路径里。
- `POST /api/a2a` 内 provider 维度**显式跳过**（`skip_provider_check=True`）：到达该点
  时仓库必已由 `managed_repos` 命中或探测 ok 补录背书，注册表证据强于运行时平台卡枚举
  （枚举退化不得误拒已注册的 gitee/github 仓）。「平台不支持该 provider」由探测结论
  `unsupported` → `A2A_TARGET_INVALID_PROVIDER` 给出，与「未注册」
  （`A2A_TARGET_NOT_MANAGED`）错误码可区分。

### 5. 409 重试耗尽保留原始幂等键与理由

- `_a2a_skip_response` 增加结构化字段透传：`error_code` / `repo_key` / `resolution_source` /
  `idempotency_key`。409（`not_in_scene`、`already_taken_over`）与门禁跳过响应均带这些字段，
  调用方据此判定「重复/在途」而**不需要**改仓库键重试；本仓库内不存在任何改键重派分支。

## 范围

In scope：`src/kernel/repo_key.py`、`src/domains/runtime/a2a_repo_scope.py`、
`src/domains/runtime/event_store.py`、`src/domains/runtime/routes/webhook.py`、对应测试与本文档。

Out of scope（沿用 VOD 结论）：`_get_user_id_by_gitcode` 的 `unified_user_mapping` 补齐（#4087）、
bot token 获取与 `managed_repos` 运维配置、`autopilot-*` 标识 400（#4065/#3739/#3999）、管理台展示层。

## 验收标准

- [x] 目标仓不在 `managed_repos`：事件 `failed` + `error_code=A2A_TARGET_NOT_MANAGED` + 原 `repo_key` +
      `resolution_source`，无 `defaulting to` 改写属主，且不发起派发。
- [x] 候选键生成单测：owner 只取自已注册仓库；bot 账号 / 登录名作为 owner 直接判失败（`grape_dev_bot/grape-skills`）。
- [x] 上游 404：事件 `failed` 且 `error_code`/`repo_key` 可回读；`defer to downstream` 不再吞错、下游未确认不产生 defer。
- [x] 解析单点 `RepoKeyResolution` / `resolve_a2a_repo_key`，#4087 侧复用同一硬校验（`outbound_target_error`）。
- [x] 409 保留原始幂等键与理由，不进入改键分支。
- [x] 回归：`grape_dev_bot` 不出现在任何出站仓库路径；`grape-dev/grape-skills` 正常解析。
- [x] 全部受影响测试通过；新增单测覆盖 5 类失败路径。