# Spec: Issue #7154 — qa/issue 段归档相对目录与合并门禁前缀口径不一致

> 来源：Issue Agent 发布的 Spec（2026-12-16 评论），随单承接，不改写范围。
> Target branch: weekly-mys | Target base sha: 749ec0e49d44a4b4b954dc1710e4298838b55c8a

## Objective

- 统一「归档写入侧相对目录」与「合并门禁（merge gate）检查前缀」两套口径，使任一 Issue（含 qa/issue 段）归档后 `pr_changes_match_manifest` 能命中全部 qa_required 文件，merge gate 正常通过、PR 可合入。
- 补齐 `base_sha_mismatch` 场景的自愈重试路径，使 done 场景重跑可恢复，不再卡死。
- 用户：所有经 qa 段归档后需要合入 PR 的任务链路；价值：消除「归档成功但门禁必挂」的确定性阻断。
- 成功标准：qa/issue 段归档后 merge gate 一次通过率恢复，且不再出现 base_sha_mismatch 导致的不可恢复重跑。

## Scope

### In Scope

- 归档写入侧相对目录口径（`git_archive.py`，`rel_dir = topic if policy.label == 'topic'` 的 label=topic 口径）。
- 合并门禁前缀口径（`article_common.py`，`prefix = GIT_ARCHIVE_DIR/archive_rel(tdir)` 的 `issue-{N}/{topic}` 口径）。
- manifest / 前缀检查与归档写入路径的端到端一致性及回归用例。
- `base_sha_mismatch` 的自愈重试路径（重跑 done 时可恢复）。

### Out of Scope

- 不改动无关归档策略（`scope=stage` 的段位选择语义保留）。
- 不重构归档框架整体结构，仅收敛口径与补齐重试。
- 不在本仓（`grape-dev/grape`）新建归档内核：内核由 `grape-dev/grape-skills` 的 article 流水线技能包供给。

## Technical Approach

### 方案概述

以单一权威口径 `issue-{N}/{topic}` 贯穿「归档写入相对目录 → manifest 记录 → 门禁检查前缀」，并为 base_sha_mismatch 增加有界自愈重试。

### 实现路径

1. 归档写入侧：相对目录只取 `archive_rel(tdir)`；删除 `label=topic` / `scope=stage` 回落 tdir 名的写入分支，`DEFAULT_POLICY` 同步改为 `rel_dir`。
2. manifest 生成与门禁前缀：共用 `archive_prefix(repo, tdir)`（规范目录存在时取规范口径，否则只读回退旧 `{topic}` 布局），禁止门禁处二次推导。
3. 门禁匹配：抽成 `pr_changes_match_manifest(repo, tdir, pr_files, manifest)`，`qa_required` 使用同一个生效前缀。
4. base_sha_mismatch：重跑时本地仍停旧快照、远端 tip 已前进 → fetch + ff-only 到远端 tip，一次有界自愈后按实际 tip 归档并把旧快照写 `base_declared`；ff 失败仍阻断并给明确原因。
5. 回归用例：覆盖 qa/issue 段归档后 `pr_changes_match_manifest` 命中全部 qa_required 文件、旧 `{topic}` 布局可读、以及 base_sha_mismatch 重跑自愈。

### 关键设计决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 统一口径 | issue-{N}/{topic} / label=topic | issue-{N}/{topic} | 门禁已按此口径实现，改动集中在写入侧；issue 唯一定位，避免跨 issue 同名 topic 冲突 |
| 口径计算位置 | 写入与门禁各自计算 / 共用单一函数 | 共用单一函数 | 从根因消除「两套口径」，防止再次漂移 |
| 旧布局兼容 | 删除 / 只读回退 | 只读回退 | 既有已归档 `{topic}` 布局仍可被 manifest 与门禁读取，不回写旧路径 |
| 重试策略 | 无限重试 / 有界重试 | 有界重试 + 明确失败原因 | 避免死循环，同时保证可自愈 |

## Affected Modules

| 模块 | 改动类型 | 说明 |
|------|---------|------|
| 归档写入内核（`grape/scripts/_handoff_kernel/git_archive.py`，vod/issue/coding/sre 四份同源） | 修改 | 相对目录只取 `archive_rel(tdir)`，默认策略改 `rel_dir`，补 base 自愈 |
| 归档公共/门禁（`scripts/article_common.py`，issue/sre 两份） | 修改 | 前缀与 manifest 共用 `archive_prefix`，门禁匹配抽成函数 |
| 回归测试（issue/sre 各一份） | 新增 | 口径一致、旧布局只读兼容、base_sha_mismatch 重跑自愈 |

## Acceptance Criteria

- [ ] qa/issue 段归档后，`pr_changes_match_manifest` 命中全部 qa_required 文件，merge gate 通过，PR 正常合入。
- [ ] 归档相对目录与门禁前缀由同一函数/常量产出，新增回归用例覆盖，断言路径一致。
- [ ] `base_sha_mismatch` 场景重跑 done 可在有界重试内自愈，不再卡死；无法自愈时给出明确失败原因。
- [ ] 所有现有测试通过，新增测试覆盖新行为。

## Risks & Mitigations

| Risk | Impact | Mitigation |
|------|--------|------------|
| 既有已归档路径（旧 `{topic}` 布局）读取兼容 | Med | 读取侧保留只读回退；写入侧只落规范路径 |
| 口径统一影响 `scope=stage` 的段位选择 | Med | 只收敛相对目录计算，`scope=stage` 的段位选择语义保持不变 |
| 快进自愈改写本地现场 | Med | 仅 `HEAD==旧快照` 且远端前进时尝试 `ff-only`；分叉/本地未推送提交直接阻断 |

## Open Questions

- 无