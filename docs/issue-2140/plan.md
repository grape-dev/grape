# Plan: Issue #2140 — meta.degraded_reason 原因码 + 空仓判定前置

## 基线重建
原 PR #1283 已关闭且 head 分支删除，且旧路径 `src/project_info/builder.py` 已重构为
`src/domains/runtime/project_info/builder.py`；本次以 `dev-liufei` HEAD 为基线重建实现并新开 PR。

## 切片拆解（TDD 红/绿分提交）

### 切片 1：降级原因码契约（meta.degraded_reason）+ 空仓判定前置
- **测试 seam**：`build_project_info(repo_key)` 公开函数——断言返回 dict 与落盘 `.metadata.json` 的 `degraded_reason` / `note`，不测内部实现。
- 红：`tests/runtime/test_project_info_degraded_reason.py`（空仓三信号、codegraph 缺失下空仓优先、探测失败不误判、worktree 失败、codegraph 二进制缺失/未索引、分析异常、非降级空码、lock lost 兼容）
- 绿：`src/domains/runtime/project_info/builder.py`
  1. `DEGRADED_REASON_*` 五枚举常量；
  2. `_fetch_latest_commit` 三态（sha/空串/None）+ `_fetch_branches` 失败 None 语义（区分「API 确认空」与「探测失败」）；
  3. `_is_empty_repo` 三信号 OR：branches==[] / default 不在 branches / latest_commit==''；探测失败不参与判定；
  4. 空仓判定前置：先于 codegraph 门与 worktree 分支，命中直接返回 `degraded_reason=no_source`、note 首句「仓库为空」；
  5. worktree 失败 → `worktree_prepare_failed`；探索异常 → `analysis_error`；未索引/二进制缺失 → `codegraph_unavailable`；lock lost → `unknown`；非降级 → 空串。
- 既有测试适配：`test_branches_fallback_when_api_empty` 的 mock 由 `([], "")` 改为 `(None, "")`（`[]` 现表示 API 确认空仓）。

### 切片 2：文档口径
- `help/api/02-repos.md`（权威）+ `docs/openapi/02-repos.md`：project-info 出参补 `degraded_reason` 枚举说明。
- 技能侧 grape-cli-reference.md 属 grape-skills 独立仓；本仓 `.grape/skills/**/grape-cli-reference.md` 为技能包快照，不在本单修改范围，字段说明移交 #2143 在 grape-skills 仓一并补齐。

## QA 复审修正（2026-12-21）
- `_fetch_branches` 翻页取全分支（返回 None 表示探测失败/列表不完整，不判空仓）；`_is_empty_repo` 移除死守卫。
- 分析阶段整体纳入异常归类：`_codegraph_explore` / `_codegraph_files` / `_scan_markdown` 及文档段处理均归 `analysis_error`；lock lost 抽为 `_abort_lock_lost` + `_LockLost`。
- `should_refresh` 复用 `_fetch_latest_commit`；worktree/unindexed 的 note 文案恢复基线原文，codegraph 缺失 + 文档型仓库的 note 以 `codegraph unavailable` 开头。
- commit 补 DCO `Signed-off-by`。

## 验收核对
- [x] 空仓 → degraded=true + degraded_reason=no_source，note 首句「仓库为空」，无 "analysis worktree prepare failed"
- [x] 空仓判定先于 codegraph 门（codegraph 缺失环境下空仓仍为 no_source）
- [x] worktree 失败 → worktree_prepare_failed（与 no_source 可区分）
- [x] codegraph 缺失/未索引 → codegraph_unavailable
- [x] 探测失败不误判 no_source；探索异常 → analysis_error；lock lost → unknown
- [x] degraded/note 向后兼容（degraded true/false 含义不变，note 续含既有文案）
- [x] 单测三类路径 + 文档字段说明
- [x] 现有 project-info 相关测试全部通过