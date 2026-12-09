# Issue #4224 — 方案设计（plan）

> Target Branch: `weekly-11-yaw` | 关联：spec.md / task.md

## 1. 现状锚点（weekly-11-yaw 实测）

| 位置 | 现状 |
|------|------|
| `src/api/jwt_utils.py:146/173` | `create_access_token` / `create_refresh_token` 支持 `role`，无作用域 claim |
| `src/api/deps.py:211` | `require_admin` 只校验 `role=admin` + `token_version`，无改密判定 |
| `src/domains/mgmt/admin/routes.py:73-135` | 登录/刷新直接签发全权 token；登录响应仅回显 `pwd_initial` |
| `src/domains/mgmt/admin/routes.py:145-172` | 改密已具备 `update_admin_password` + `increment_admin_token_version` + `meta=0` + 删 cookie |
| `src/api/db_setup.py:2622` | 种子 admin（`GRAPE_ADMIN_PASSWORD` > `admin123`），仅 WARNING |
| `src/api/main.py:26 _startup_security_check` | 生产 fail-closed 门禁（errors → SystemExit），被 A 进程复用 |

## 2. 设计

### 2.1 token 作用域 claim

- `scope: str = ""`：
  - `""`/缺省 → **全权**（旧 token 兼容，回归安全）；
  - `"pwd_change"` → **受限**：只允许改密相关接口；
  - 其他未知值 → **按受限处理**（fail-closed，防未来新增作用域被误当全权）。
- 常量与判定集中在 `jwt_utils`：`ADMIN_SCOPE_PWD_CHANGE`、`is_restricted_admin_scope(scope)`。
- access 与 refresh 都带 scope，刷新时按同一规则重算（见 2.3）。

### 2.2 require_admin 集中判定

```python
def require_admin(request: Request = None, authorization: str = Header(None)) -> dict:
    ...  # 原：签名/type role/uid/token_version 校验
    if is_restricted_admin_scope(payload.get("scope")) and not _admin_scope_exempt(request):
        raise HTTPException(403, {"code":403,"error_code":"PASSWORD_CHANGE_REQUIRED",
                                 "message":"须先修改初始密码后才能访问管理接口 / Password change required"})
```

- 豁免集合 `_ADMIN_SCOPE_EXEMPT = {("POST", "/api/admin/change-password"), ("GET", "/api/admin/status")}`；
  路径按 `rstrip("/")` 归一，方法大小写归一。status 本就公开，列入豁免为纵深防御。
- 判定放在 `token_version` 校验之后：失效版本先 401，避免泄露作用域语义。
- `request` 参数置于首位且带默认值，保证既有 `Depends(require_admin)` 与测试 override 不受影响。

### 2.3 登录 / 刷新签发

- 登录：`restricted = get_meta_value("admin_pwd_initial") == "1"` → 双 token 均带 `scope=pwd_change`。
- 刷新：`restricted = (refresh payload.scope == pwd_change) or (meta admin_pwd_initial == "1")`
  → 轮换签发的新 access/refresh 继续受限，堵住「受限 token → /refresh → 全权 token」绕过；
  改密后 meta=0 且 token_version +1（旧 refresh 版本失配），状态自愈。
- 改密：沿用既有流程（写 meta=0 + bump token_version + 删 refresh cookie），不改语义。

### 2.4 生产默认口令门禁（B 案）

- `db_setup.default_admin_password_active()`：判定默认口令是否仍生效——
  `admin` 账号存在且（`meta admin_pwd_initial == "1"` 或 口令哈希 == `sha256("admin123")`）。
  任何异常一律返回 False（不因检测失败阻断启动），检测结果只影响生产门禁。
- `db_setup.check_default_admin_password_policy()`：生产且生效且未显式允许 →
  返回错误文案；`GRAPE_ALLOW_DEFAULT_ADMIN_PASSWORD=1` 显式放行（WARNING 留痕）。
- `main.py::_startup_security_check` 生产段把该文案 append 进 `errors`，复用既有
  fail-closed（`raise SystemExit`）——A 进程启动即拒绝；B/C 进程不受影响。
- 非生产环境仅 WARNING，不阻断（本地/测试用默认口令是既有约定）。

### 2.5 前端

- `AdminView.vue::jsonFetch` 统一拦截 `403 PASSWORD_CHANGE_REQUIRED`（含 refresh-retry 路径）：
  打开不可跳过的改密弹窗，不再弹错误 toast。
- 登录返回 `pwd_initial=true` → 直接打开强制改密弹窗（隐藏「跳过」）；关闭按钮在强制态无效。
- `locales/{zh,en}/admin.json` 增加受限态弹窗文案 `pwd_modal.desc_forced`；`PASSWORD_CHANGE_REQUIRED` 由前端按 `error_code` 识别，不新增词条。

## 3. 风险与对策

| 风险 | 影响 | 对策 |
|------|------|------|
| 作用域误判致管理台全 403 | 高 | 缺省 scope = 全权（旧 token / 已改密环境不变）；仅改密后 `meta=1` 才受限 |
| 刷新绕过 | 高 | 刷新按 payload + meta 双重判定，受限态随轮换延续（专测覆盖） |
| 已有测试使用 `Depends` override | 中 | override 绕过整条鉴权链，不受影响 |
| 生产升级遇默认口令拒启 | 中 | 显式开关 `GRAPE_ALLOW_DEFAULT_ADMIN_PASSWORD=1` + 明确日志引导 |
| 前端不识别新错误码 | 中 | `api()` 集中拦截 + i18n 兜底文案 |

## 4. 验证

- 新增 `tests/test_issue_4224_admin_pwd_initial_scope.py`（受限/全权/改密/刷新/生产门禁）。
- 回归：`tests/test_admin_whitelist_user_crud.py`、`tests/test_auth_routes.py`、
  `tests/test_deploy_contract.py`（C3 源码契约需保持）、`tests/test_security_hardening.py`、
  `tests/test_openapi.py`。