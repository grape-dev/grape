# Issue #4224 — 任务拆解（task）

> Target Branch: `weekly-11-yaw` | 每个任务一个原子提交

| # | 任务 | 文件 | 验证 |
|---|------|------|------|
| 1 | token 作用域 claim + 受限判定常量 | `src/api/jwt_utils.py` | 单测：签发/校验 scope、缺省无 scope |
| 2 | `require_admin` 限域闸门 + 403 `PASSWORD_CHANGE_REQUIRED` + 豁免名单 | `src/api/deps.py` | 单测：受限 token 调 users/config 403、change-password 放行 |
| 3 | 登录/刷新签发作用域（刷新延续受限） | `src/domains/mgmt/admin/routes.py` | 集成测：登录→403→refresh→仍 403 |
| 4 | 改密后旧 token 失效 + 全权恢复 | `src/domains/mgmt/admin/routes.py`（沿用既有流程） | 集成测：改密→旧 token 401→重登 200 |
| 5 | 生产默认口令门禁（检测 + 显式开关） | `src/api/db_setup.py`、`src/api/main.py` | 单测：生产+默认口令→策略告警；显式开关放行 |
| 6 | 前端受限态强制改密（拦截 403 + 不可跳过弹窗 + i18n） | `src/api/static/admin.html`、`js/admin.js`、`locales/{zh,en}/admin.json` | 手工/静态断言 |
| 7 | 新增测试 + 全量回归 | `tests/test_issue_4224_admin_pwd_initial_scope.py` | `pytest -q` |

## 完成定义（DoD）

- 6 条验收标准全部有对应测试或明确验证方式；
- `pytest tests -q` 无新增失败；
- Spec v2 实现口径 3 条（刷新延续 / 判定收敛 require_admin / 豁免名单）逐条落地并在 PR 描述引用。