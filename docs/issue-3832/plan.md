# Issue #3832 方案设计

## 结构

```
路由 org_dispatches.py ──▶ org_guard.py（唯一判定面）──▶ get_member_role / get_dispatch_creator
                                     │
                                     └──▶ org_metrics.observe_authz_shadow（对拍样本）
```

## 决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 路由层 admin 前置 | 保留 / 移除 | 移除，判定交 guard | 路由 admin 拦截先于矩阵判定执行，矩阵 allow(own_org) 永不可达 |
| 取消/重试判据 | 仅 can(delete) / 创建者 ∨ can(delete/run) | 创建者 ∨ 管理员侧 | 恢复创建者语义，同时保留管理员代操作 |
| 缺创建者的历史批次 | 放开 / 管理员侧兜底 | 管理员侧兜底 | 归属事实不可知，放开等于允许成员冒充他人批次所有者 |
| shadow legacy 取值 | 硬编码 allow / 按真实角色算 | 按真实角色算 | 硬编码使分歧恒 0，指标失去观测意义 |
| 分歧值的存放 | 指标内加派生标签 / 查询期求差 | 查询期求差（`legacy != decision`） | 派生值与标签对重复存储，两处都可能漂移 |

## 改动点

1. `src/domains/mgmt/routes/org_guard.py`（新增）：`guard_dispatch_create` / `guard_dispatch_cancel` /
   `guard_dispatch_retry`，各自算 legacy 与新语义决策，先记 shadow 样本再放行或 403。
2. `src/domains/mgmt/org_dispatch.py`：`get_dispatch_creator(org_id, dispatch_id)`——归属事实读取，
   跨组织或未记录创建者返回空串。
3. `src/kernel/org_metrics.py`：`grape_org_dispatch_authz_shadow_total{endpoint,legacy,decision}`
   计数器 + `observe_authz_shadow`；未安装收集器时为空操作，口径与既有 `observe_*` 一致。
4. `src/domains/mgmt/routes/org_dispatches.py`：`create`/`cancel`/`retry` 去掉 `_require_admin`，
   改由 guard 判定；`_require_team_org` 前置与业务调用不变。
5. `tests/mgmt/test_issue_3832_dispatch_authz.py`：验收矩阵 9 例（路由层判定，下派域打桩）。

## 风险与代价

- 移除 admin 前置后，成员可建批次：越权面由「非成员 403 + 他人批次 403」用例兜住。
- shadow 只落样本不落放行依据：legacy 语义是观测面，不参与判定，避免回滚档变成提权口。

## 失效条件

若权限 v2 统一账本后续合入 `arch-weekly-11-yaw`，本 guard 的角色读取与矩阵格应改由账本提供，
shadow 样本也随之切换到 v2 对拍通道；届时本模块的 `_is_admin_side` 判定需删除而不是叠加。