# Issue #3832 需求文档（Spec 落地版）

> 基线：`arch-weekly-11-yaw`（与运行时 `GRAPE_WORK_BRANCH` 一致）。上游 Spec v3 见 Issue #3832 评论。

## 目标

1. 权限矩阵项 `org_member × org:dispatch × create=allow(own_org)` 在 `POST /api/orgs/{org_id}/dispatches` 上真正可达。
2. 恢复批次取消/重试的「创建者」语义：本人可管自己的批次，他人批次需管理员侧权限。
3. shadow 对拍的 legacy 决策取自真实角色，指标不再恒 0。

## 基线事实（决定实现形态）

`arch-weekly-11-yaw` 上没有权限 v2 的统一 guard 层（`org_guard.py`、`authz_shadow`、矩阵账本均不存在），
下派路由当时是 `_require_team_org → _require_admin` 的 admin 独占。Spec 的「修改 guard」在此基线上是
「建立该 guard 并让路由以它为唯一判定面」；矩阵项以成员身份 + 资源归属事实表达，不搬运未合入的 v2 账本体系。

## 语义定义

| 端点 | 旧行为（legacy） | 新语义（guard 判定） | 分歧样本 |
|------|-----------------|---------------------|---------|
| `create` | 仅 owner/admin（`_require_admin`） | 本组织成员（own_org） | 成员建批次：legacy=deny / decision=allow |
| `cancel` | 仅 owner/admin | 成员 ∧（创建者本人 ∨ 管理员侧） | 成员取消自己批次 |
| `retry` | 仅 owner/admin | 同上（run 格与 delete 格同口径） | 成员重试自己批次 |

创建者归属缺失（历史批次 `created_by` 为空）时不放开创建者豁免，退化为管理员侧判定。

## 非目标

- 不搬运权限 v2 统一账本（`feat/permission-impl` 的矩阵/对拍体系，属另一条在途工作）。
- 不改下派业务逻辑（目标解析、context 快照、`done_when`）、组织角色体系、前端。

## 验收标准

- [x] org_member 建 own_org 批次 → 201
- [x] member 取消自己批次 → 200
- [x] member 取消他人批次 → 403
- [x] 非成员建批次 → 403
- [x] shadow 指标出现非 0 样本，且成员建批次产生真实分歧样本
- [x] 现有 mgmt 测试通过
- [x] 新增用例覆盖上述矩阵