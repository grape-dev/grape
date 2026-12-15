# Spec: Issue #6583 派发链间歇性吞单

## 目标

让 A2A 派发链的每一次交办都可判定：要么下游被派发、执行并产出，要么显式失败、
留回执并按策略重试；消除「零消息停滞」「节点 completed 零产出」「基础设施失败
直接终态 failed」三类静默吞单。

## 范围

1. 前置检测 / 节点判定三态化：`proceed` / `fail(reason, phase)` / `skip(reason, phase)`；
   `fail` 与 `skip` 都必须落显式失败或审计事件，禁止静默返回。
2. A2A 派发回执：`accepted → dispatched → picked → started / failed(error_class)`，
   幂等键 = issue + 目标节点 + event seq。
3. 有界重试（派发期）：派发期引擎不可达时最多 2 次，30s/120s 退避；目标节点
   存在活跃事件时拒绝重试，防止双跑。执行期模型流瞬时异常沿用既有 #403 的预算
   重试口径，不在本条范围内。
4. 收尾断言：result 为空、仅开场白/计划句或无交付证据的事件不得标记 completed。
5. 失败分层：sandbox_evict / SIGKILL / exit=-9 / OOM / 执行器不可达归 infra，
   走重派 + 既有 `pipeline_failure_notify` 告警；业务失败按普通 failed 收口。

## 非目标

- 不重复实现 #6587 的停滞收割逻辑，`failure_class` 语义与相邻单共用。
- 不改造前端看板。
- 不新增独立告警通道，复用现有失败通知。

## 验收标准

- [ ] 节点判定未命中时事件流/审计可见 reason + phase，不再零消息停滞。
- [ ] A2A 事件落盘带派发回执，失败转 `failed(error_class)`，过程可查。
- [ ] 空结果 / 仅开场白结果被收尾断言拒绝，不标记 completed。
- [ ] infra 失败分类为可重试并进入重派，耗尽后触发既有失败告警。
- [ ] 新增四段闭环单测；现有相关测试通过（基线既有失败除外）。