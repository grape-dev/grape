# Spec: Issue #5439 tasks complete 多复盘链并发收口连续 503

> 来源：Issue Agent Spec（评论 id=206728215），开发基线 weekly-mys。

## 目标
- 降低 `tasks complete` 收口写入的锁竞争，瞬时锁等待由服务端有界退避重试收敛。
- 重试预算耗尽仍 503 时，返回 `Retry-After`（默认 30s，落在 30–60s）与可重试信号。
- 并发收口不产生重复写入/重复自报，终态幂等与 CAS 语义不变。

## 范围
- In：`POST /api/tasks/complete` 收口路径锁等待有界退避重试；503 响应语义；
  并发 complete 回归测试与锁重试指标。
- Out：CLI（grape-cli 仓）侧 503 幂等重试；存储引擎更换；GET 读侧根因深挖。

## 验收标准
- [x] ≥4 并发 complete 全部成功，无重复写入
- [x] 瞬时锁等待由服务端梯度退避自动重试并最终成功（含「持锁超过单次等锁预算但落在总预算内」的 4 并发压测）
- [x] 退避梯度 1s→2s→4s→8s→16s 在默认预算下逐档可达（预算只计等锁时长，sleep 不计入）
- [x] 重试耗尽 503 携带 `Retry-After`（30–60s）与 `retryable=true`
- [x] 新增并发/重试/耗尽回归测试，既有测试通过
