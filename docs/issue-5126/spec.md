# Spec: Issue #5126 — codearts-acp 探活恒失败（impl 未注册）与健康分 100 误导

> 来源：Issue #5126 Spec（issue agent 发布，评级 ready，评论 id=205349501）| 目标分支：weekly-13-zj（缺口在部署树/worker 包，非本仓分支）

## Objective
让 codearts-acp 在宿主在线时通过 ACP 探活并可被派发；「descriptor 声明 acp_handshake 但 impl 未注册」
在加载/onboarding 期显性失败；probe 失败时 health_score 不再为 100。

成功标准：实例 probe_status=ok 且健康分与 probe 一致、事件流有 codearts-acp 成功记录、
两项回归测试通过（部署后由 SRE 验证）。

## 现状（代码核验）
1. 注册缺口：主干 `probe_dispatch.py::_ACP_IMPLS` 缺少 `codearts_acp`（本仓目标分支已常驻注册项，
   线上报错 = 部署构建未含该注册）。
2. 无启动守卫：`descriptor.py` 对 acp_handshake 只校验 `probe.impl` 非空，不校验是否在 `_ACP_IMPLS`
   注册 → descriptor 过校验、探活必失败。
3. 健康分口径不一致：`health_scorer.py::_fetch_heartbeat` 对远端 runtime 只看 `last_seen_at`，
   不判 `status`/healthy/probe；真源 `health.py::engine_health_ok` 要求
   status∈{online,active}+healthy+心跳新鲜。18049/18050 last_seen 新鲜但 status=offline
   → heartbeat=True → total=0 → 返回 100。

## Scope
### In Scope
- descriptor 加载期校验 `probe.impl` 已在 `probe_dispatch._ACP_IMPLS` 注册（错误含 canonical+impl）。
- `health.py` 新增 `is_engine_reachable` 统一可达性真源（engine_health_ok + 远端 probe 闸）。
- `health_scorer._fetch_heartbeat` 复用该真源；probe/status 失败 → heartbeat False → score=0；
  保留本机 direct 分支与在线用例。探活硬失败判据统一为 `PROBE_FAILURE_STATUSES`
  （至少覆盖 worker 实际上报的 `fail` 与旧值 `failed`），新库 `healthy=NULL` 判 unhealthy。
- 回归测试 `tests/runtime/test_5126_codearts_acp_probe_registration_guard.py`。

### Out of Scope
- #5037（宿主失联）、#4938（events 过滤）；
- 探活实现本体重写（`agents/codearts_acp.py::_probe_codearts_acp` 已具备）。

## Acceptance Criteria
- [x] 声明 acp_handshake 且 impl 未注册 → 加载期报显性错误（含引擎名与 impl），单测覆盖
- [x] 远端 status=offline + last_seen 新鲜 + total=0 → health_score=0，单测覆盖
- [x] 远端 status=online + 心跳新鲜 + probe_status=fail/failed → health_score=0，单测覆盖
- [x] 远端 status=online + 心跳新鲜 + 新库 healthy=NULL → 判 unhealthy（不 fail-open），单测覆盖
- [x] 远端 status=online + 无历史 → 100（不误伤）
- [ ] 实例 probe_status=ok、health_score 与 probe 一致；事件流有 codearts-acp 成功记录（部署后 SRE 验证）
- [x] 现有测试全通过，新增测试覆盖新守卫

## Risks
口径收紧可能误判在线引擎 → 复用 `engine_health_ok` 真源并保留 online 用例；descriptor 校验
可能循环导入 → 惰性 import + 单测锁定；旧库缺 `healthy/installed/probe_status` 列 →
回退 3 列心跳快照，不因列缺失判死；注册与校验须同批合入主线并由 SRE 部署复跑探针。
