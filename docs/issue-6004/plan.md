# Issue #6004 方案设计（Plan）

## 1. 数据源

| 项 | 现状 | 方案 |
|----|------|------|
| 弹窗平台集合 | 仓库列表 `repo_key` 前缀去重；无仓库时回退 `localStorage.user.bindings` | `/auth/platform-links` 的 `providers`（服务端已合并身份绑定 ∪ PAT 可用，且过滤不可用凭据） |
| 渲染门槛 | `platforms.length > 1` | `createPlatforms.length > 0` |
| 空态 | 选择区直接消失、无解释 | 原因提示 + 去账户页绑定/更新凭据动作 |
| 仓库列表筛选栏 | 仓库前缀口径 | 不改（Out of Scope） |

服务端 `/auth/platform-links`（`src/domains/mgmt/routes/auth.py::_repo_platform_links`）
返回 `providers` = 可用（身份绑定与 PAT 并集、剔除 token 不可用）、`needs_reauth` /
`credential_broken` / `credential_error` 供前端区分「未绑定」与「凭据失效」。

## 2. 实现路径

1. `src/api/frontend/app/src/lib/repo-provider.js` 新增纯函数
   `createPlatformChoices(providers, labelOf, order)`：去重、按平台固定优先级排序、
   映射平台名。便于单测（node 直接 import）。
2. `ReposView.vue`
   - 新增 `linkProviders / linkNeedsReauth / linkCredentialBroken / linkLoaded / linkLoading / linkLoadFailed` 状态；
   - `loadPlatformLinks()` 调 `/auth/platform-links`；成功用 `providers`，失败回退
     本地绑定 ∪ 仓库前缀（失败模式，避免功能退化）；
   - `createPlatforms` computed = `createPlatformChoices(可用来源, label, PLATFORM_ORDER)`；
   - 模板：选择区 `v-if="createPlatforms.length"`（不再 `> 1`），`v-for` 改 `createPlatforms`；
     空态 / 加载态分支；提交按钮在无可用平台时禁用；
   - `openCreateModal` 默认 provider 取 `createPlatforms[0]`，打开后刷新链接并校正 provider；
   - 创建成功后刷新链接。
3. `shell/locales/{zh,en}/repos.json` 新增 `create.no_platform_unbound` /
   `no_platform_cred` / `go_bind` / `platform_loading` / `err_no_platform`（zh/en 对齐）。
4. `ReposView.vue` 增加空态 scoped 样式（避免硬编码中文，文案全走 i18n）。

## 3. 关键决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 集合是否并入仓库前缀 | 正常路径不并；仅接口失败回退 | 与仓库列表解耦、根治死锁；失败回退保证可用性 |
| 单平台渲染 | 渲染并高亮当前选中 | 用户需知道建到哪个平台 |
| 默认平台 | `createPlatforms[0]`（固定优先级排序） | 与旧行为一致（gitcode 优先） |
| 无可用平台 | 禁用提交 + 原因提示 + 动作 | 禁止静默空白与无效提交 |

## 4. 风险

| 风险 | 缓解 |
|------|------|
| 集合口径影响已有账号默认选中 | 复用 `PLATFORM_ORDER` 排序；回归测试断言 |
| 凭据校验接口失败 | 回退本地绑定 ∪ 仓库前缀，保留可重试 |
| 两处口径不一致 | Issue 明确 Out of Scope，筛选栏不改 |