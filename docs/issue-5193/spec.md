# Spec: Issue #5193 — a2a status 与 a2a handoff 托管校验不一致

## Objective
统一 `GET /api/a2a/status` 与 `POST /api/a2a`（handoff）对同一 repository 的「托管仓库」判定与候选键归一，消除查询侧与派发侧分叉。

## Scope
### In Scope
- 抽取 status / handoff 共用的托管目标判定函数（含候选键归一）。
- handoff 已受理（候选键下已有被受理 a2a 事件）的仓库，status 视为已知目标、能查到交办事件。
- 未托管仓库两侧返回一致的 `A2A_TARGET_NOT_MANAGED`，错误体保留 `attempted_keys`。
- 补充回归测试。

### Out of Scope
- A2A 派发/执行状态机与其它业务逻辑。
- 新增命令 / 改变 CLI 入参。
- 前端展示与文案。

## Acceptance Criteria
- [x] handoff 成功的同一 repository，status 不再返回 `A2A_TARGET_NOT_MANAGED`，且能查到交办事件。
- [x] status 与 handoff 复用同一判定实现/归一规则（`resolve_a2a_target`）。
- [x] 未托管仓库两侧一致报错，候选键可解释。
- [x] 现有测试通过，新增回归用例覆盖上述场景。