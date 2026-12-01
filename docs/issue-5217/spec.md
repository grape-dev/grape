# Spec: Issue #5217 — classify meta 在 fill-empty 重判期间报上一轮 success，轮询误判终态

> Target Branch: weekly-mys
> 来源：Issue [issue agent] Spec 评论（id=205712832，评级 ready），本文件为仓内存档同步。

## Objective
fill-empty 重判（rerun）启动时，classify 阶段 meta 立即进入运行中状态；新产物落盘后再写
终态与新 `output_hash` / `updated_at`。可选追加 `fill_round` 轮次字段，供调用方区分
「本轮终态」与「上一轮终态」。

## Scope
### In Scope
- 重判启动时把对应 stage 的 meta 置为 running，并隔离上一轮终态与旧 `output_hash` 的对外可见性
- 新产物落盘时一次性/原子更新终态 + `output_hash` + `updated_at`
- 新增 `fill_round`（纯增量字段，向后兼容），每次重判 +1
- `/api/vod/runs/{id}` 读取时返回同轮一致的 meta 组合
- 覆盖状态迁移（重判启动 → running → 终态）的测试，并回归既有按 status 轮询的调用方

### Out of Scope
- analysis-coding-classify runbook 文案调整（属 grape-skills 资产，服务端契约落地后单独跟进）
- 轮询方自身的重试/超时策略改造

## Technical Approach

### 接入边界（关键）
`POST step/classify/run`、`GET /api/vod/runs/{id}` 与 run/stage meta 存储点均在**任务编排
运行时（vod 服务）**内；本仓 `grape` 只提供共享组件。因此本仓交付：

1. 唯一实现 `src/domains/runtime/engine/run_stage_meta.py`；
2. 接入契约与消费方改动清单：`docs/issue-5217/integration.md`；
3. 状态迁移 / 多次重判 / 向后兼容回归：`tests/runtime/test_issue_5217_run_stage_meta.py`。

不接入下列改动，则生产不会在重判首拍置 running，Spec 验收仍不闭环。

### 实现路径
1. 重判触发路径：进入 classify 阶段前调用 `begin_stage_round`（或 `StageMetaFile.begin`），
   置 `status/state=running`、`fill_round+1`、本轮 `output_hash` 清空，旧值隔离到内部字段。
2. 产物落盘路径：`finish_stage_round` 组装终态（success/failed）+ 新 `output_hash` +
   `updated_at`，由 `atomic_write_json`（tmp + `os.replace`）整体原子替换。
3. 读取路径：`GET /api/vod/runs/{id}` 组装 meta 时用 `expose_stage_meta` / `StageMetaFile.view`，
   非终态轮强制 `output_hash` 为空，内部 `prev_*` 不下发，`fill_round` 缺省 0。
4. 测试：状态迁移、多次重判单调递增、无「终态 + 旧 hash」组合、旧调用方向后兼容。

## Acceptance Criteria
- [ ] 触发 fill-empty 重判后立即读取 meta，对应 stage `status=running`，且不把上一轮
      `output_hash` 当本轮结果返回。
- [ ] 重判完成前任意时刻读取，均不出现 `status=success` 但 `output_hash` / `updated_at`
      仍为上一轮的组合。
- [ ] 新产物落盘后 meta 一次性更新为终态 + 新 `output_hash`，`updated_at` 随之变化。
- [ ] `fill_round` 重判后较上一轮 +1，同一 run 多次重判单调递增。
- [ ] 新增状态迁移测试，既有按 status 轮询的调用方向后兼容。
- [ ] 所有现有测试通过。

## Risks & Mitigations
| Risk | Impact | Mitigation |
|------|--------|------------|
| 状态重置与并发读取竞态 | Med | `atomic_write_json` + 锁内「读-改-原子写」单轮快照 |
| 新增字段影响旧调用方 | Low | 纯增量字段，旧 `status`/`output_hash` 语义不变 |
| 多路径重判覆盖不全 | Med | 统一组件入口，消费方改动清单逐点对齐 |