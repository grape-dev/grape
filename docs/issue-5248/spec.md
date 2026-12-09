# Issue #5248 需求文档（Spec）

## 目标
修复平台 runtime 两类 P0 闭环缺陷，开发基线 `weekly-mys`：

1. worker 会话 token（`tk_`）在**任务执行期**过期后无自愈路径，引擎重启续跑 worker 仍携带失效 token。
2. 任务被系统级联取消后，**已完成节点**无法通过标准链路轻量交棒，只能整节点重派并重复落产物。

## 范围
- T1：执行期 token 自愈 + 续签端点（`service.py` 续签/主动轮换 + 快照回写；新增续签端点；claim 过期短路改为可续签）。
- T2：引擎重启续跑（orphan 回收回炉）强制 `force=True` 重铸 token。
- T3：已完成节点轻量交棒（`tasks complete` 支持 `next_hop`；`a2a-redo` 放宽至 cancelled；A2A 取消门禁放行已完成节点）。
- T4：上述场景回归测试。

## 非目标
- 不修 #9631（恢复提示指向错误进程）。
- 不重写 #4933 `cascade_resume` 语义，仅补齐未覆盖场景。
- 禁止整节点重跑 / 重复落产物。

## 验收标准
- [x] 执行期 token 即将/已过期时自动续签或重签发，并在后续调用生效。
- [x] 引擎重启续跑 worker 拿到重新铸造的有效 token。
- [x] 提供可用续签入口（`POST /api/tasks/{task_id}/token/renew`，供 `grape auth renew` 对接）。
- [x] 级联取消后已完成节点可通过 `next_hop` / `a2a-redo` 轻量交棒，不重跑本节点。
- [x] 轻量交棒幂等，不重复落事件/产物。
- [x] 回归测试通过，既有相关测试不回归。