# Issue #6031 Spec：PR 变更文件翻页收敛 + 三形态取全

## 目标
把仓内 `/pulls/{n}/files` 变更文件翻页实现收敛为唯一实现：`merge_gate` 与
`files_enrich` 委派 #6022 的 `_pull_files_payload` / `_pull_files_fetch_all`，
让 GitLab `{changes:[...]}` 形态不再空跑，并让 GitCode 大 PR 不再重复下载全量。

## 现状（代码事实，2026-12-06 复测）

取数点实测 **3 处**（issue 标题写「4 处」偏高；`guard_impact.py` 那一处翻的是
`/contents`，不是同一端点）：

- `src/api/merge_gate.py:331` `_pull_files_all_pages`：仅 `isinstance(part, list)` 判定。
  对 GitLab `{changes:[...]}`（dict）→ 首页即 break → 未合并 PR 冲突扫描**空跑**；
  对 GitCode（顶层数组，但**忽略 page/per_page**）→ 翻满 20 页、每页重下一份全量，
  最终 `files` 里有 20 倍重复条目（205 文件 PR 实测 4100 条 / 205 唯一）。
- `src/domains/runtime/vcs/files_enrich.py:40` `fetch_files_via_api`：同样仅认顶层数组，
  GitLab 形态下 PR 事件 `payload.files` 补齐恒 `[]`。
- `src/api/git_repo_api.py` 路由实现（#6022 唯一实现）。

更正原有表述：「GitCode `{files:[...]}` 形态恒取空」**不成立**——GitCode v5 实测返回
顶层数组，老代码能读到（空的是 GitLab `changes` 与假设中的 `{files}` 包装）。

## 期望行为
- 两处委派 #6022 唯一实现，不再维护第二套翻页循环。
- 三形态（GitHub 顶层数组 / GitCode 顶层数组且不分页 / GitLab `{changes}`）均取全。
- 上游无总数时不得把页内条数当总数；上游不分页时不得重复下载。
- **取数出口即完成 `.patch.diff` 归一**：消费方（冲突扫描）读 `patch.diff`，GitLab 的
  diff 在顶层 `.diff`，不归一则「取到了文件也扫不到内容」（实测：`{'diff':…}` →
  `hard_hits={}`；`{'patch':{'diff':…}}` → 2 处命中）。
- 不完整（页数封顶 / 上游截断 / 形态未知）必须留信号，不得静默返回部分列表。

## 验收标准
- [x] `merge_gate._pull_files_all_pages` 与 `files_enrich.fetch_files_via_api`
      在三形态下均取全变更文件（用例固化）。
- [x] 仓内 `/pulls/{n}/files` 翻页实现收敛为 1 处，形态识别与总数推导同源。
- [x] 无总数场景不得把页内条数当总数（用例固化）。
- [x] GitLab 形态下 merge gate 冲突扫描能命中（`.patch.diff` 归一后）。
- [x] 不完整时 `log.warning` 留痕（此前 `complete` 标志在委派处被丢弃）。

## 依赖
唯一实现来自 #6022（PR #3019）；本分支与 #6022 / #6032 同一条线，不再单独 cherry-pick
到旧基线（原 PR #3025 基于 weekly-mys，落后 weekly-13-zrr 150 个提交且与 #3019 内容逐字节
相同 → 合并顺序无解）。