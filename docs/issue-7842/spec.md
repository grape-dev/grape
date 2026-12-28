# Issue #7842 — 权限与访问控制修复在 arch-weekly-11-yaw 落地（Spec）

## 目标

承接 PR #4545 的 6 项权限与访问控制修复，在目标基线 `arch-weekly-11-yaw` 上保持与
daily 版本一致，并验证前端缓存键按目标基线源树重算。

## 范围

1. 未托管仓库写守卫：`check_repo_write_access` 增加 `is_repo_hosted` 校验，未托管写请求
   返回 403 `code=unhosted`，与读守卫对齐。
2. `/api/authz/effective` 仅当 `subject` 与 `actor` 均为调用方本人（`actor` 为空视为
   本人）时豁免 `org.member.read`；他人主体保持 fail-closed。
3. `sandbox_admin` 管理接口统一使用 `require_no_session_token_or_admin`，`_require_admin`
   识别 `token_type=admin` / `is_platform_admin` / `is_admin` / `admin_accounts.is_super`。
4. `repos` 场景推荐配置保存、仓库 bot-token 读取的参数校验/未托管状态先于权限守卫；
   `scenes/{id}` 读权限守卫保持在场景解析之前，避免未授权枚举仓库场景。
5. `PermissionsView` 无组织读权限时保留个人权限展示，新增 `org_no_access_hint` 中/英文案。
6. 组织页二级页签（角色与权限 / 成员管理）增加层级样式，主 tab 与深链不变。

## 非目标

- 不改动主 tab 与深链路由语义；
- 不引入新权限体系或外部依赖；
- 不调整与权限无关的业务域。

## 验收

- 未托管业务写请求 403 `unhosted`；`/api/authz/effective` 本人可查、他人主体 403。
- `sandbox_admin` 两个测试文件依赖注入与鉴权口径更新并通过。
- 权限页无组织读权限分支行为用例通过，个人权限与 API Key 初始化保留。
- 前端 bundle/cache ratchet 与权限页 JS 行为用例通过。
- 前端缓存键按 `arch-weekly-11-yaw` 源树重算并同步冻结表。