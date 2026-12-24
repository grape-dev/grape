# Issue #6718 Spec：confirm-done 外关 GitHub 孪生仓前校验编号映射

## 目标
confirm-done 关闭 GitCode 主平台 Issue 后，对同仓 GitHub 孪生行不再直接复用 GitCode 编号外关：孪生平台编号空间不同（GitHub 侧实测 #1–#38，GitCode 已 #67xx），上游对不存在编号恒 404。外关前校验该编号在孪生平台确有镜像件，缺失记 `skipped`（预期），不再记 `failed`、不再向调用方回「Issue 关闭失败」。

## 现状（缺陷）
- `src/domains/runtime/routes/issues.py::_close_vcs_issues()` 对 `_mirror_repo_keys()` 返回的 `github:*` 孪生行直接调 `_try_close_issue_for_repo(repo_key, 主平台编号, user)` → `close_issue` 必然 404。
- `_try_close_issue_for_repo()` 里的 `get_issue_state` 探针 404 落 `negative-cached` WARN（TTL 60s），随后仍发起 `close_issue`；404 记 `failed`。
- `message` 聚合对全部平台值取 `failed`，主平台成功后仍回「Issue 关闭失败：仓库未配置可用凭据或上游拒绝…」。

量化（Loki prod 2026-12-13 22:07–23:07 +0800）：`confirm-done: close_issue … 404` 499 条/小时，`issue ref negative-cached` 515 条/小时。

## 需求行为
1. 孪生侧外关前校验编号映射：上游明确 404（编号未镜像）→ 结果 `skipped`，且不发起 `close_issue`；上游存在同编号件才关闭。
2. 孪生探针的 404 属预期，不落 `negative-cached` WARN；永久缺失按 `repo_key+ident` 落 24h 负缓存，TTL 内零上游调用。
3. 不可判定（鉴权/网络）时不盲关：记 `skipped` 并留 WARN；鉴权失败仍走既有用户 token 刷新 / bot 兜底链。
4. `issue_closed.message` 只由主平台结果派生（`failed` / `bot_token_failed`）；孪生侧失败只记日志与计数，不进 user-facing 文案。
5. 外关规则不变：仅「非 GitHub 主仓 → 其 GitHub 孪生行」单向；GitHub 主仓永不外关。

## 验收标准
- 孪生编号缺失：`issue_closed[github] == "skipped"`，无 `github` PATCH 上游调用，`message == ""`，无 `negative-cached` WARN。
- 孪生编号存在：正常关闭，结果 `success`。
- 同一 `repo_key+ident` 连续 confirm-done：TTL 内孪生探针上游调用 = 1。
- 主平台失败：`message` 保留「Issue 关闭失败…」；主平台成功而孪生失败：`message` 为空。
- 现有相关测试通过（含手工排除仓库基线既存失败项）。

## 范围外
- 不改 GitHub 主仓关闭语义、不改 GitCode 主平台关闭流程。
- 不新增跨平台编号自动回填/同步。
- 不改通用读路径（pipeline / ref 解析）自身写入的 60s 负缓存回收口径：24h 只由孪生外关探针写入，避免「新编号/新授权被长缓存吞掉」的恢复风险扩散到全部读路径。