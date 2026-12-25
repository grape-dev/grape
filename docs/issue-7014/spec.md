# Spec: Issue #7014 — project info 基线 degraded 标记与实际占位内容矛盾

> 复用 Issue 已发布 Spec（2026-12-16），不做第二份设计。Target branch: weekly-mys。

## Objective
- 修正 `repos project info` 基线降级标记计算：`project-graph.md` / `project-capabilities.md` 各段实为 CodeGraph-missing 占位时，`meta.degraded` 必须为 `true`。
- 新增 `meta.degraded_reasons` 输出，区分「无 CodeGraph 索引」与「内容缺失」。
- 用户：所有依赖 project info 基线判定可用性的下游 Agent（vod/issue/coding 等）。
- 成功标准：占位场景不再出现 `degraded=false`，有索引仓库不回归。

## 现状（复现与根因）
- 复现：codegraph 可用但分析副本无 `.codegraph/` 索引时，`project info` 返回 `meta.degraded=false`、`baseline_kind=code`，
  而各段实为 `✗ CodeGraph isn't available here — no .codegraph/ index exists ...` / `✗ CodeGraph not initialized` 占位。
- 根因：`src/domains/runtime/project_info/builder.py` 的 `_CODEGRAPH_UNINDEXED_MARKERS` 未覆盖 CodeGraph 实际占位文案，
  `_codegraph_unindexed()` 在 `build_project_info` 中漏判 → 走 else 分支置 `degraded=false`、`baseline_kind=code`。

## Scope
### In Scope
- 修正 unindexed 判定文案集合，覆盖实际 CodeGraph 占位输出；以 `.codegraph/` 目录存在性做第二信号。
- 占位场景统一置 `degraded=true`，`baseline_kind=placeholder`。
- 输出 `meta.degraded_reasons`（`no_codegraph_index` / `missing_sections` / `codegraph_unavailable` 等）。
- 既有降级分支（二进制缺失 / worktree 失败 / 锁丢失 / 正常索引 / 文档型）同步写入 reasons，正常路径置空。
### Out of Scope
- 不负责安装/初始化 CodeGraph 索引本身。
- 不改动有正常索引仓库的基线内容生成逻辑。
- 不改 CLI 侧展示协议以外字段。

## Technical Approach
1. `_CODEGRAPH_UNINDEXED_MARKERS` 扩充 `codegraph isn't available` / `no .codegraph/ index exists` / `codegraph not initialized`。
2. `_codegraph_index_missing(work)`：分析副本（含 `.git` 标记）缺 `.codegraph/` 目录 → 索引缺失信号。
3. `_codegraph_degraded_reasons(work, texts)`：索引缺失 → `no_codegraph_index`；索引在但段内容缺（`no relevant code found`）→ `missing_sections`。
4. `build_project_info` unindexed 分支：`degraded=true`、`baseline_kind=placeholder`（索引缺失）/ `code`（仅内容缺失）、写 `degraded_reasons`；
   其余降级分支各自补 reasons，正常与文档分支清空 `degraded_reasons`。
5. `repos.py` project-info 端点与 `load_project_info`：meta 原样透出，不覆盖 degraded/degraded_reasons（已确认，不改）。

## Acceptance Criteria
- [ ] 无 `.codegraph/` 索引仓库执行 `repos project info` 返回 `meta.degraded=true` + `baseline_kind=placeholder`，不再出现 degraded=false + 全占位组合；
- [ ] 返回体含 `meta.degraded_reasons` 说明原因（如 `no_codegraph_index`）；
- [ ] 有正常索引仓库仍为 `degraded=false`、`baseline_kind=code`、各段为真实内容（不回归）；
- [ ] 现有测试通过，并新增占位/正常两类用例覆盖。

## Risks & Mitigations
| Risk | Impact | Mitigation |
|------|--------|------------|
| 文案标记随 codegraph 版本变化再次漏判 | Med | 同时以 `.codegraph/` 目录存在性 + 输出特征双判 |
| 已落盘旧基线（degraded=false + 占位）在下次重建前仍被读取 | Low | 下次刷新（commit 变化 / 7 天过期 / degraded 恢复路径）重建即修正 |

优先级：P2。来源：grape-dev/grape#7014（用户反馈 41631）。