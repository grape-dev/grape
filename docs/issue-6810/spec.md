# Issue #6810 需求：GRAPE_SERVER_URL 注入失败在 dispatched 之前阻断

## 目标
派发链为每个 Agent 任务稳定注入业务 API 基址 `GRAPE_SERVER_URL`；漏注入（任务 env
既无可用基址、也无 degraded 标记）时在 `dispatched` 之前直接失败并告警，不再先建
task 再于引擎侧以 `[server_url_missing]` 空转失败（#4507 回归，1 小时 31 条）。

## 范围
- 所有入队入口统一经 `engine.service.enqueue_task`：落库前若调用方未带
  `GRAPE_SERVER_URL` 则补解析注入，再对漏注入收口判定——覆盖主派发链、重派、
  chat、IM、scheduler/autopilot。
- 统一注入失败指标 `grape_business_api_task_env_inject_fail_total{reason}`。

## 验收
- 任何入队入口都不会落下没有 `GRAPE_SERVER_URL` 的任务：未注入则补注入（有值 / 空+degraded），
  对应 `server_url_missing` 归零。
- 补注入后仍为空且无 degraded 标记（guard=off 空候选等漏基址）时不建 task，
  事件 failed/blocked 并告警。
- 带 degraded 标记的空基址属 #6700 探测失败分支，由 #6672 承接，本单不阻断。
- 「无候选」与「候选全被拒」计入同一指标的不同 reason，且一次解析只记一次。
- 既有注入成功路径与 fail-closed 守卫行为不变，回归测试覆盖。