# Issue #4224 — 管理员初始口令登录强制改密（服务端受限 token）

> Target Branch: `weekly-11-yaw` | 类型：缺陷修复（P0 / security）| 依据：Issue 正文 + Spec v2（Issue 评论 id=203364301）

## 背景

首次部署会种子管理员账号 `admin`，口令优先级 `GRAPE_ADMIN_PASSWORD` > 默认 `admin123`，
同时写入 meta `admin_pwd_initial=1`。但该标记只在前端弹提示，**服务端没有任何强制**：
登录成功即签发全权 access/refresh token（`role=admin`），`require_admin` 只校验
`role=admin` + `admin_accounts.token_version`，不判改密状态。公网可达即等于后台可接管。

## 目标

- 管理员使用初始/默认口令登录后，服务端强制先改密：未改密只得到**受限 token**。
- 受限 token 仅可调用改密接口（状态接口本就公开），其余管理接口返回
  `403` + 错误码 `PASSWORD_CHANGE_REQUIRED`。
- 改密成功后旧 token 全部失效，重新登录得到全权 token；已改密环境零回归。
- 生产环境仍在使用默认口令且未显式允许时，启动门禁拒绝启动。

## 范围

### In Scope
- `src/api/jwt_utils.py`：token 增加 `scope` claim（缺省 = 全权，向后兼容）。
- `src/api/deps.py::require_admin`：受限作用域集中判定 + 豁免名单 + 统一 403 错误码。
- `src/domains/mgmt/admin/routes.py`：登录/刷新按改密状态签发作用域；刷新必须延续受限态。
- `src/api/db_setup.py` + `src/api/main.py`：生产默认口令启动门禁（显式开关可放行）。
- `src/api/static/admin.html` / `admin.js` / `locales/{zh,en}/admin.json`：受限态强制改密弹窗。
- 新增测试：受限/全权/改密/刷新延续/生产门禁。

### Out of Scope
- 不改管理台视觉与交互重构（仅受限态强制改密）。
- 不改普通用户改密逻辑，不扩展密码复杂度策略。
- 不改 admin 账号与 `user_accounts` 的隔离模型。

## 验收标准

1. 默认口令登录后 `GET /api/admin/users`、`GET /api/admin/config` 均返回 403，body 含
   `PASSWORD_CHANGE_REQUIRED`（"须先改密"）。
2. 同一 token 调 `POST /api/admin/change-password` 成功；改密后重新登录，上述接口恢复 200。
3. `GET /api/admin/status` 未改密 `pwd_initial=true`，改密后 `false`（该接口本身公开无鉴权）。
4. 已改密环境行为完全不变（回归）。
5. 生产模式默认口令检测生效（拒绝启动，`GRAPE_ALLOW_DEFAULT_ADMIN_PASSWORD=1` 显式放行）。
6. 改密后旧受限 token 失效；新增测试覆盖受限/全权/改密/生产防护，现有测试全通过。

## 实现口径（来自 Spec v2 承接复核，不改变验收标准）

1. `/api/admin/refresh` 用 refresh cookie 轮换签发——受限作用域必须随轮换继续携带，
   否则「受限 token → /refresh → 全权 token」构成绕过路径。
2. 作用域判定收敛在 `require_admin` 内；本分支无 `get_current_user_or_api_key_or_admin`
   （#3855 在其它分支），实测直接解 JWT 取 `role=admin` 的入口只有 `require_admin` 一处。
3. `GET /api/admin/status` 现为公开无鉴权端点，豁免名单实际只需 `POST /api/admin/change-password`
   （status 一并列入豁免集合作为纵深防御）。
4. 生产默认口令校验复用 `security_config.is_production()` 与 `db_setup.py` 的 `admin123` 分支。