# Issue #6924 — 88-sandbox 容量预检/排队口径/容量一致性

## 背景
cubesandbox `88-sandbox` 建箱返回 CubeMaster 130597 `no_more_resource`，1h 内多次 setup
失败，QA 任务长时间排队；#4449 的退避重试已生效但仍无法消除反复试错与排队不可见。

## 目标（对齐 Issue Agent Spec 评论）
1. 派发/建箱前容量预检：无槽位直接排队，记 `queue_reason`，不反复试错建箱。
2. 排队态口径：事件结果携带机器可读 `queue_reason`；STALL 观测不把等容量的任务判为静默卡死。
3. 容量一致性：provider 声明 `max_sandboxes` 与真实池容量不一致时可被校验发现并告警。

## 范围
- 调度/排队/事件写回、STALL 观测、容量口径审计与告警。
- 不做：CubeMaster 侧扩缩容实现；#4695/#6766/#5400 各自根因；#6618 路由补齐。

## 验收
- 建箱失败前已有 `precheck_should_queue` 容量预检（既有 #4449/#5400 落地）。
- `no_more_resource` 回队事件结果携带 `queue_reason=no_more_resource`。
- 等容量的 running 任务（退避占位有效期内）不判 `STALL_DETECTED`；占位过期照常暴露。
- 声明 `max_sandboxes` 尚有余量却仍 `no_more_resource` → 记 `SANDBOX_CAPACITY_INCONSISTENT`
  审计条目 + `GrapeSandboxCapacityInconsistent` 告警。
- 既有退避重试不回退，回归测试通过。