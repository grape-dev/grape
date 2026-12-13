# Plan: Issue #6477

## 实现路径

1. 新增 `src/api/frontend/app/src/lib/repo-order.js`：
   - `captureFavoriteOrder(repos, identity)`：按展示身份（`repo_key` 含平台前缀）记录载入时的 `is_favorite`/`favorite_at`；
   - `compareReposForDisplay(a, b, favoriteOrder, identity)`：第一键取快照关注组（组内 `favorite_at` 倒序），其后沿用托管/加入/创建时间/名称次序。
2. `ReposView.vue`：
   - `watch(repos, ...)` 在 `repos.value` 被替换（首屏、`/repos/member`、`/repos/sync`、建仓后刷新）时重建快照；
   - `allRepos` 用 `compareReposForDisplay` 替换本地比较器；
   - `toggleFavorite` 仍以 `repoIdentity(r)` 作为 `repo_key` 写入，成功后只改该行状态。
3. 测试：
   - JS 行为测试直接导入 `repo-order.js`，模拟点击后状态变更，断言列表次序不变、重新载入后关注项置顶、同名仓跨平台独立；
   - Python 测试直接用路由与 `user_db` 断言同名仓跨平台只关注指定键。

## 关键决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 点击后是否即时重排 | 不重排，载入时固化 | 即时重排导致点击目标跳位，是本次错位根因；刷新后仍按服务端关注优先 |
| 排序实现位置 | 抽到 `lib/repo-order.js` 纯函数 | 可行为级单测，避免只做源码字符串断言 |
| 后端 | 不改，仅加回归 | `_favorite_repo_key_or_400` 已按精确 `repo_key` 命中，无需改动 |

## 风险与缓解

| 风险 | 影响 | 缓解 |
|------|------|------|
| 快照未随筛选/搜索更新导致关注项次序滞后 | 低 | 快照只随列表数据替换更新，筛选/搜索不改变基础次序，符合「点击不重排」 |
| 同名仓跨平台键冲突复发 | 中 | 快照键与写入键均复用 `repoIdentity`，回归覆盖双平台同名仓 |