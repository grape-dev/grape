# Spec: Issue #7926 — 私有仓库派发隔离与专属 workagent 硬约束

## 目标
私有仓库任务只能派发给 Loop 绑定的、已授权专属 workagent；专属 workagent 处于拒派中/不可用/未配置时保持等待重派或明确失败并告警，禁止降级公共 worker。

## 范围
- 派发决策层（候选过滤、场景池、selector、定向派发、重派兜底）对私有仓库执行专属 workagent 硬约束。
- 认领层拦截：公共/未授权 worker 不得认领私有仓库任务。
- 私有仓库未绑定 Loop 专属 workagent、仅绑定公共 worker、selector 仅命中公共 worker 时 fail-closed 并记录原因码。
- 公共仓库/公共流水线原有广播、fallback 行为保持不变。

## 验收
- [x] 私有仓任务不落入公共 worker 候选集合。
- [x] 专属 workagent 未配置/不可用/仅公共 worker 时保持等待重派或明确失败，原因码可追溯。
- [x] 私有仓专属 workagent 可用时按 Loop 配置正常执行。
- [x] 公共流水线场景不受影响。
- [x] 回归测试覆盖私有仓专属绑定/未绑定/公共 worker 拦截/selector/定向/认领场景。
