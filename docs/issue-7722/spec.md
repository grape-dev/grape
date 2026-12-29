# Issue #7722 — 空仓库 dispatch 基线状态与首次 push 恢复

## Objective
空仓库首次派发时识别远端无引用状态，给出确定性 `empty_repo` 基线口径：不按不存在的
`origin/<default>` 解析 target base sha，不产出 `target_base_sha_unresolved`，预检/增量
门禁跳过默认分支比较；首次 push 建立远端引用后自动恢复默认分支基线。

## Scope
- `src/domains/runtime/vcs`：远端分支列表/空仓探测。
- `src/domains/runtime/engine`：分支 tip 解析、基线快照、预检/工作区基线闸门、push 快照校验。
- `src/kernel`：`empty_repo` 快照契约、基线三元解析、prompt 口径。
- `src/api` / `src/domains/runtime/pipeline`：派发卡片元数据与任务 env 传播。
- `tests/runtime`：空仓 dispatch 与首次 push 前后回归测试。

## Acceptance Criteria
- [ ] 空仓库 dispatch 明确标记 `empty_repo`，不出现 `target_base_sha_unresolved`。
- [ ] 空仓场景预检/增量门禁跳过 `origin/<default>...HEAD` 比较，不走 ambiguous argument。
- [ ] 首次 push 后远端引用存在，基线解析与门禁自动恢复默认分支口径。
- [ ] `pytest -q tests/runtime` 相关回归与现有相关测试通过。
