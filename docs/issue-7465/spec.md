# Spec: Issue #7465 — confirm_issue_done 状态未命中仍写 stage=done

## 目标

消除 `status=pending_review + stage=done` 的不可自愈死单：状态未真实变更时不得推进
stage，stage=done 只允许落在已收敛的 status 上，存量错位单由巡检自愈回落。

## 范围

- `src/domains/runtime/issues_center.py`
  - `confirm_issue_done` 的 `skip_stage_if_no_change` 默认改为 True；
  - 新增巡检自愈 `reconcile_done_stage_inconsistency`：`pending_review` /
    `awaiting_input` + `stage=done` 回落 `_resume_stage(owner_agent)` 并留痕，
    写后回读校验落库结果。
- `src/api/session_store.py`
  - `set_issue_stage(...,"done",...)` 写前校验 issue.status ∈ (completed, cancelled)，
    不满足拒绝写并 WARN，覆盖所有直接调用点。
- `src/domains/runtime/pipeline/event_pipeline.py`、`src/domains/runtime/routes/chat.py`
  - 指令通道调用点显式传 `skip_stage_if_no_change=True`。
- `src/api/patrol.py`
  - 巡检主循环（leader 轮）执行自愈，异常不影响其余巡检动作。

## 语义

- `pending_review` 单收到合法人工确认：随 `extra_statuses` 一起收敛为
  `completed + stage=done`；未携带该状态的调用在 `affected=0` 时零副作用，禁止半动作。
- 自愈只处理明确不一致的组合，`completed + done` 等合法终态不改动。

## 依赖与交付约束

- 与 #7466（开发者指令无边界子串匹配）属同一修复单元，成对合入并互相引用；
- 交叉验收四条用例：误命中 + pending_review / 误命中 + active|processing /
  真实 /done + active|processing / 真实 /done + pending_review。

## 验收

- [ ] `affected=0` 时 status/stage 均不变；
- [ ] 非终态 status 上显式要求推进 done 被拒绝并 WARN；
- [ ] `pending_review` 合法确认落 `completed + stage=done`；
- [ ] `pending_review`/`awaiting_input` + `done` 被自愈回落到 owner 阶段；
- [ ] 既有测试通过，新增回归覆盖上述路径。