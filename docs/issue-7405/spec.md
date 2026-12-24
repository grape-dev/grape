# Issue #7405 — 403 可判别 reason / 不可达仓负缓存 / 任务超阈值收敛

## 目标

让「事件作用域 403」可判别、可收敛：调用方能区分 `event_scope_denied`（可修权限）/
`repo_unavailable`（终态）/ `repo_unbound`（终态）；不可达仓纳入统一负缓存，订阅侧按
300/900/3600s 退避、达阈值停用并只发一条汇总告警；上游不可达超阈值的任务置
failed 并通知归属人。

## 现状（根因）

1. `src/domains/runtime/routes/issues.py::_enforce_session_repo_scope` 只抛
   `{code:403, message:"会话 token 无权访问该仓库事件"}`——「无权限」与「仓库不可达」
   返回同一 403，调用方无法判别终态，只能无限重试（hd-vector/pmloop 实测 120 次/小时、≥12h）。
2. `src/domains/runtime/vcs/issue_poll_breaker.py` 的仓级永久失败只认 404/410；403 只做
   调用方 `(repo_key, operation)` 键级 1h 退避，**永不写仓级台账、永不停止订阅**。
3. 上游不可达时任务没有兜底：`agent_tasks` 停在 running/dispatched 直到人工发现
   （#2 停在 vod 阶段 8 天）。
4. `/pipeline` 读入口此前未过会话作用域守卫，同一 (token, target) 与 detail/events 口径不同。

## 范围

- 新增单一 reason 派生原语 `src/api/event_scope_reason.py`，四个读入口（detail / events /
  pipeline / status，外加 repo 级 events 列表）共用同一 403 出口。
- 403 分支入仓级负缓存：仅当**平台仓储凭据**读到 403 且 `/repos` 探测确认仓库不存在时
  写 `vcs_unreachable`，沿用既有 300/900/3600 退避档位；达阈值（默认 5）停用订阅并输出
  一条汇总告警。
- 任务收敛：`SWEEPER` 周期入口按 `started_at` 阈值（默认 24h，env 可调）挑出「仓不可达
  且任务超时」的行；warn 档只告警，enforce 档复用 `fail_task` 置 failed + 通知归属人。

## 不在范围

- 404/410 死仓链路（#6608/#6632）、读权限口径重构（#7157/#1009）、上游 provider 重试策略、
  前端展示改动。
- 不新增表/列，不做迁移，不改事件作用域判定矩阵（不放宽任何拒绝）。

## 验收

- [x] 四个读入口对同一 (token, target) 返回相同 decision 与 reason；reason ∈ 三分支。
- [x] 默认拒绝不变：非会话仓/非关联仓仍 403（pipeline 补齐守卫，判定矩阵不变）。
- [x] 仅权限缺失（仓可达）→ `event_scope_denied`，不进入停用链路。
- [x] 不可达仓：300/900/3600s 退避，5 次后停用且仅一条汇总告警。
- [x] 任务超阈值：warn 档仅告警；enforce 档置 failed、幂等、通知归属人。
- [x] 现有测试全绿 + 新增用例覆盖上述四条。