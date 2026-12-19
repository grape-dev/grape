# Issue #7596 — 方案设计

## 改动
1. `repo_key.py`
   - 新增常量 `REPO_IDENTITY_ERR_OWNER_RESERVED = "REPO_IDENTITY_RESERVED_WORD"` 与
     `_RESERVED_OWNER_SEGMENTS`（顶层 API 资源词）。
   - `validate_owner_repo` 在基本段校验后、bot 判定前校验 `owner.lower()` 是否命中保留词。
2. `git_repo_api.py`
   - `_repo_identity_error_detail` 为新错误码返回 400 结构化 detail；既有 `_repo_token_identity`
     已在校验失败时抛 400，路由层零改动。
3. `repo_archive_watch.py`
   - 新增 `_repo_key_identity_error`（`parse_repo_key` + `validate_owner_repo`，带 provider 方言）。
   - `observe_repo_archived` 在 `_should_emit`/任务探测前门控：非法 ident 复用 `_should_emit`
     去重后只记一次 `log.debug`，返回 `emitted=False`，不写 `log_audit`、不发 WARNING。
     结构判定异常时降级为合法（保持观测链 fail-open）。

## 测试 seam
- `validate_owner_repo` 纯函数：保留词 / repo 段 / GitLab 命名空间。
- FastAPI `TestClient` + `_vcs_req` 捕获：幽灵路径 400 零上游；pulls 路由参数绑定。
- `observe_repo_archived` + `log_audit`/logger 捕获：非法 ident 静默与去重。