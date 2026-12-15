# Spec: Issue #6336 — [reland #3561] 建单外呼降级（平台先落库 + 预分配 issue_number）

> 基线：`weekly-mys`；评级：ready（reland #3561，同修复点复用分析）

## 目标
`POST /api/issues/{owner}/{repo}` 建单改为「平台先落库立即返回 + 预分配 issue_number +
GitCode Issue 异步补挂/降级」，外部慢/失败时建单 P95 < 500ms，补挂失败不阻断建单。

## 范围
- 请求周期：本地查重 + 场景预校验 + 预分配 issue_number + 落 `issue_external_sync` 行。
- 外部建单超时且对账不到 → 降级返回预分配号，后台 worker 按 2s 巡检补挂。
- 状态机 pending→syncing→synced/failed；失败 15/30/60s 指数退避（上限 1h）+ 补偿重挂。
- 后台权威查重命中既有单 → 不重复建单，卡键迁移到既有号（webhook 先到按标题收敛）。
- issues detail 透出 `external_sync`；预分配号在补挂完成前可查询。

## 不做
- 不改响应契约字段与 GitCode API 语义；不覆盖建单以外的同步链路。

## 验收
- [x] 快路径：外部秒回，响应 issue_number=外部号，契约与旧同步链一致。
- [x] 慢/超时：返回预分配号 + external_sync=pending，不阻断建单。
- [x] 后台补挂成功：卡键迁移（preassigned→actual）+ 建档 + 场景/流水线收尾。
- [x] 5xx/失败：failed + attempts + 退避；补偿重挂可收敛。
- [x] 后台查重命中不重复建单；detail 透出 external_sync。
