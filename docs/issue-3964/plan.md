# Plan: Issue #3964

## 落点

- `src/domains/runtime/engine/a2a_dispatch_refresh.py`：刷新逻辑。
  - `find_previous_dispatch()`：经 `runtime.public.a2a_previous_event_row` 按
    `seq <?` 取同 Issue + Agent 严格早于当前事件的最近一条 a2a_event，给出上一轮
    seq/head。
  - `build_refresh_fields()`：实时 head 与最近 QA 结论合成新 context；无论原
    context 是否已含实时 head，都合入最新结论；实时 head 或结论读取失败标 stale
    并按快照时间保留派发前上下文。
  - `apply_a2a_dispatch_refresh()`：首次派发短路；重复派发写回 payload / evt /
    事件库；无 PR 编号的重复派发仍写 redispatch 标记并降级为 stale。
- `src/domains/runtime/engine/qa_verdict_dispatch_guard.py`：`read_latest_qa_verdict`
  返回结论与读取错误；`latest_qa_verdict` 保持只返回结论。刷新据此区分「暂无结论」
  与「读取失败」。
- `src/kernel/a2a_redispatch_fields.py`：刷新字段名单源常量，刷新模块与
  `prompt_builder` 共用。
- `src/domains/runtime/public/__init__.py`：新增 `a2a_previous_event_row` 具名查询
  （按 `seq < current` 过滤），并登记到 `_ANY_QUERIES` / `PUBLIC_PRIMITIVES`。
- `src/api/a2a_dispatch.py`：`run_a2a_dispatch` 在准入、去重、重排与引擎可达性
  判定之后、实际交付之前调用刷新，复用已解析的 `delivery_sha` 作为实时 head；
  刷新异常不阻断派发。
- `contracts/a2a_handoff.schema.json`：payload 增补可选 `redispatch` / `stale` /
  `snapshot_at` / `refresh_head_sha`。
- `docs/issue-3964/*`：规格、方案、任务。

## 关键决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 重复派发判定 | 同 Issue + Agent 且 `seq < 当前` 的历史 a2a_event | 覆盖入队后 head 前进、失败重派与同 run 重派，不受最近窗口条数限制 |
| 实时 head 来源 | 复用 `apply_a2a_sha_authority` 的 `delivery_sha`，缺失才单次读取 | 一次外呼，与交付 sha 同源 |
| 结论来源 | `latest_qa_verdict` 的最新审查结论，缺失写暂无审查结论 | 旧派发摘要只留审计字段，不进 context |
| context 重写 | 一律用刷新后的 head 与最新结论重建 | 同 head 复审更新结论后重派也能下发最新结论 |
| 读取失败 | `stale=true` + `snapshot_at` + 派发前上下文 | head 或结论读取失败都显式降级，不静默用旧值 |
| 首次派发 | 直接返回，不读 PR | 行为不变、零额外延迟 |

## 测试

`tests/runtime/test_issue_3964_redispatch_refresh.py`：首次派发不变、重复派发刷新
head/结论并打标、同 head 复审后合入最新结论、历史事件超过 20 条仍识别上一轮、
head/结论读取失败标 stale、无 PR 重复派发写标并标 stale、失败轮后重派、
经 `run_a2a_dispatch` 端到端、prompt 渲染与契约校验。
