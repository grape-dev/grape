# Spec: Issue #4246 — 未托管仓库权限口径统一

> 目标分支: `arch-weekly-11-ljt`（原 `arch-weekly-11-yaw`，Issue #4246 改基后重建）

## Objective
让「未托管仓库」在平台所有仓库级读接口上表现一致——默认统一 403，并在错误体给出机器可识别错误码 `unhosted`，客户端据此判断"该仓库未托管"并引导托管。

- 成功标准：同一未托管仓库逐接口返回码与错误码完全一致；已托管仓库无回归；会话令牌作用域不匹配仍 403 且错误码可区分。

## Scope
### In Scope
- `/api/repos/<o>/<r>/project-info` 增加托管校验。
- `/api/settings/gitcode-repo/<o>/<r>` 增加托管校验。
- 抽出统一托管校验 `ensure_repo_hosted` / `is_repo_hosted` 与 `UnhostedRepoError`。
- dashboard / pipeline 现有 403 路径复用同一错误体。
- 统一错误体：`{"detail": {"code":"unhosted","message":"...","repo":"<o/r>","host_required":true}}`
  （与 `HTTPException` 的 FastAPI 信封一致，错误码在 `detail` 层；前端按 `body.detail.code` 解析）。

### Out of Scope
- 不改托管/解除托管的业务写接口语义。
- 不做前端改造，仅提供错误码契约。
- 不放宽任何身份/作用域校验。

## Technical Approach（方案 A）
所有仓库级读接口按「身份/作用域校验 → 托管校验」顺序执行；未托管一律 403 `unhosted`。

1. 新增 `src/domains/mgmt/repo_hosting.py`：`UnhostedRepoError`、`is_repo_hosted`、`ensure_repo_hosted`。
2. `src/domains/mgmt/user/db.py` 新增 `managed_repo_exists`（只判定全局托管行，不 JOIN `user_repos`）。
3. project-info / settings 接入托管校验；dashboard / pipeline 的 `check_repo_access` 在用户无权限时区分「未托管」与「已托管但无权」。
4. 异常处理器注册 `UnhostedRepoError` → 403 + 标准错误体。
5. project-info 作用域不匹配使用 `code=scope_mismatch`（保留 `error_code=REPO_SCOPE_MISMATCH`）。

## Acceptance Criteria
- [x] 未托管仓库 project-info / settings / dashboard / pipeline 均 403，`code=unhosted`、`host_required=true`
- [x] 已托管仓库上述接口全部 200
- [x] 会话令牌作用域不匹配仍 403，`code=scope_mismatch`
- [x] 三种矩阵测试覆盖（未托管 / 已托管 / 作用域不匹配）
- [x] 相关现有测试通过
- [x] （复审 R1）登记写法与请求路径大小写不一致的已托管仓仍 200（`repo_key_candidates_ci` + 大小写不敏感判定）
- [x] （复审 R3）托管判定查询不出时不落到未托管：`LockAcquireTimeout` → 503 + `Retry-After`（#4295），其它查询异常按已托管失败开放
- [x] （复审 R2）新增回归登记进 `.github/workflows/lint.yml`，CI 可复算用例数