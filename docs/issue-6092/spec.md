# Issue #6092 Spec — 流水线派发两连缺陷根治

## 目标

根治两类高频派发缺陷：

- **A 断链**：节点 `completed` 后不自动交办下游（vod→issue→coding→qa→sre）。
- **B 错配**：建单按关键词路由导致场景与任务类型不匹配，且无可见回显/换场景通道。

## 范围

### In Scope

- 编排收尾自动交办下游节点：`issue+target_agent` 幂等、失败留痕、保留续跑/人工补发兜底。
- 建单任务类型前缀约束路由：`[deploy-verify]`/`[release]` 必须含 `sre`，`[fix]` 必须含 `coding`。
- 建单响应回显实际场景 + 节点链 + 约束判定；错配自动改派到满足节点链的场景。
- scene-market 对已应用仓库场景回显引擎全离线标记。
- 显式 `scene_id` 已支持（保持优先），错配场景继续走既有跨流水线 handoff（保留 Issue 编号，不废弃重建）。

### Out of Scope

- 不重写场景引擎/设备侧能力。
- 不替换 sre-rescue 哨兵。
- 不改变各责任田业务语义。

## 验收

- 节点 `coding` completed 且 `next=qa` 时自动派发 qa，重复调用被幂等键拦截。
- 无引擎/场景全离线时自动交办显式失败并回落续跑/告警，不落死事件。
- `[deploy-verify]` 显式选择无 sre 场景被 400 拒绝并给出候选场景；自动路由改派到含 sre 场景。
- 建单响应带 `scene_id`/`node_chain`/`routing`。
- 已应用仓库场景在线状态全离线时 market 列表 `health.all_offline=true`。
- 现有 handoff/scene 回归测试通过。