# Plan: Issue #7014 — 占位基线降级标记

## 方案

全部改动集中在 `src/domains/runtime/project_info/builder.py`，不动 CLI 与端点透传：

1. `_CODEGRAPH_UNINDEXED_MARKERS`：补 `codegraph isn't available` / `no .codegraph/ index exists` / `codegraph not initialized`。
   `_codegraph_unindexed` 现有语义（含 `no relevant code found`、首段空串）保持不变，避免改变既有降级触发面。
2. `_codegraph_index_missing(work)`：仅对真实分析副本（存在 `.git` 标记的检出目录）判定 `.codegraph/` 缺失；
   非检出目录/测试替身不作为唯一信号，避免把命令输出特征之外的因素当结论。
3. `_codegraph_degraded_reasons(work, texts)`：返回原因列表——
   索引缺失 → `["no_codegraph_index"]`；索引在但段内容缺 → `["missing_sections"]`。
4. `build_project_info`：
   - `elif unindexed`：`degraded=true`；reason 含 `no_codegraph_index` 时 `baseline_kind=placeholder`，
     仅内容缺失时保持 `code`；note 随原因区分；写 `degraded_reasons`。
   - 既有降级分支补 reasons：二进制缺失 `codegraph_unavailable`、worktree 失败 `analysis_worktree_failed`、
     锁丢失 `build_interrupted`。
   - 正常代码分支与文档型分支：`degraded_reasons=[]`（清掉旧 meta 残留）。
5. `repos.py` / `engine/service.py` 已确认原样透出 meta，不改。

## 兼容性

- 正常索引仓库：四段真实内容 → 不触发 unindexed，`degraded=false`，`baseline_kind=code`，与改造前一致。
- 仅内容缺失（索引在、explore 查询无命中）：仍 `degraded=true`（原行为），`baseline_kind` 保持 `code`，reason=`missing_sections`。
- 文档型仓库：docs 分支先于 unindexed 判定，`baseline_kind=docs` 不变。

## 测试

`tests/runtime/test_issue_7014_placeholder_degraded.py`：
- 占位文案（`isn't available` / `not initialized` / `no .codegraph/ index exists`）→ degraded=true、placeholder、reasons 含 `no_codegraph_index`；
- 真实副本（`.git`）无 `.codegraph/` 目录 → 索引目录第二信号命中；
- 正常索引副本（`.git` + `.codegraph/` + 真实内容）→ degraded=false、reasons 为空、baseline_kind=code；
- 仅内容缺失 → degraded=true、reasons=`missing_sections`、baseline_kind=code；
- 既有降级分支 reasons（不可用 / worktree 失败 / 锁丢失）。
既有用例 `test_mixed_repo_unindexed_stays_degraded` 的 `baseline_kind` 断言更新为 `placeholder`（占位即 placeholder 语义）。