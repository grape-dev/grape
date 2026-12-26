# Issue #8032 — 需求规格：A2A 入口支持嵌套命名空间仓库

## 目标
让托管在 GitLab 嵌套 group/subgroup（多级命名空间）下的仓库能够正常完成 A2A 交办，
不再在 VOD 最后一步因 `invalid_repository` 被阻断。

## 现状
- `parse_repo_key` / `RepoKeyResolution` 已支持多级命名空间与 `provider:` 前缀。
- A2A 三个入口仍以「斜杠数 == 1」作为仓库合法性判据，且校验发生在剥离 `provider:` 前缀之前：
  - `POST /api/a2a` early 校验（`src/domains/runtime/a2a_dispatch.py`）
  - `GET /api/a2a/status`（`src/domains/runtime/routes/webhook.py`）
  - `POST /api/a2a/base-sha/resolve`（`src/domains/runtime/routes/webhook.py`）
- `src/domains/runtime/routes/issues.py` `_a2a_identity` 按首个 `/` 推断 owner，嵌套
  命名空间下取到顶层组而非正确 owner。

## 期望行为
- `repository` 接受 ≥2 段路径与 `provider:owner/repo[...]` 形式 repo_key；
- 三处入口统一使用同一 helper 校验，错误信息说明允许嵌套命名空间；
- 非法值（缺段、空段、`.`/`..` 段、空白段等）仍返回 400 `invalid_repository`；
- `_a2a_identity` 显式账号优先，缺省按 provider 方言取 owner（GitLab 家族 owner 可含 `/`）。

## 范围
- 在 `src/domains/runtime/a2a_repo_scope.py` 新增统一校验 helper；
- 替换三处 A2A 仓库校验；A2A 事件变更入口保持原有宽松校验不变；
- 修正 `_a2a_identity` 的 owner/account 推断；
- 新增 `tests/runtime/test_issue_8032_a2a_nested_repository.py` 覆盖放行/拒绝矩阵。

## 非目标
- 不改动 provider 解析层、托管层既有能力；
- 不做前端与文档站展示改动；
- 不改动与仓库格式无关的接口。

## 验收标准
- [x] `a/b/c`、`gitlab-imom:a/b/c` 在 `POST /api/a2a`、`GET /api/a2a/status`、
      `POST /api/a2a/base-sha/resolve`、handoff 链路均放行；
- [x] 非法值 `a`、`a//b`、`/a/b`、`a/../b` 返回 400 `invalid_repository`；
- [x] 三处校验复用统一 helper，错误信息含允许嵌套命名空间语义；
- [x] `_a2a_identity` 在嵌套命名空间下得到正确 owner/account；
- [x] 既有 A2A 测试回归通过。
