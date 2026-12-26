# Issue #7154 · 实施计划与落点说明

## 结论（先读）

缺陷实现点不在 `grape-dev/grape`：`git_archive` 归档内核与 `article_common` 门禁都由
`grape-dev/grape-skills` 的 article 流水线技能包供给（`skills/coding/content-generation/article-coding`、
`skills/issue/feedback-loop/article-issue`、`skills/sre/app-release/article-sre`、
`skills/vod/feedback-loop/article-vod`），本仓 `weekly-mys` 全历史均无这两个文件。

本任务会话的授权范围只有 `grape-dev/grape`：`grape git clone/clone-push grape-skills` 的
凭据注入返回 403（“仓库不在授权范围”）。因此本 PR 交付**根因分析 + 可直接套用的补丁 +
在 grape-skills 基线上实测通过的回归用例与验证记录**，不凭空在本仓新建同名内核。
后续需以 `grape-dev/grape-skills` 为实现仓库重派 coding 套用本补丁并建 PR。

## 根因

基线 `grape-skills@6d89548a` 的 `ARCHIVE_POLICY["qa"/"issue"]` 已是 `label=rel_dir`，
写入侧按 `archive_rel(tdir)` 落 `issue-{N}/{topic}/`；`DEFAULT_POLICY.label=topic` 只作用于
未登记的 stage（补丁对其收敛仍成立，但不是 qa/issue 的分歧来源）。真实分歧在读取与门禁两侧：

| 位置 | 基线代码 | 口径 |
|------|----------|------|
| 读取侧 `scripts/article_common.py` | `artifact_manifest`：规范目录缺失时回退旧 `{topic}/`（只读兼容） | 实际存在哪份目录就读哪份 |
| 门禁侧 `scripts/article_common.py` | `prefix = f"{GIT_ARCHIVE_DIR}/{archive_rel(tdir)}/"`，`qa_required = prefix + REQUIRED_ARTIFACTS["qa"]` | 固定 `issue-{N}/{topic}/` |

旧 `{topic}/` 归档已存在于分支时，`artifact_manifest` 回退读到旧目录，但
`pr_changes_match_manifest` 仍按规范前缀过滤 `actual` 并生成 `qa_required`，命中数恒为 0
→ `match=False` → `reason=merge_gate_failed`。迁移/重跑后新旧目录共存（mixed）时，
若门禁只认单一生效前缀，旧目录产物会被判为多余变更。读取回退与门禁前缀各算一套，
是“归档成功但门禁必挂”的直接原因。

`base_sha_mismatch` 侧：重跑 done 时本地分支仍停在旧快照、远端 tip 已前进，内核只留证据并
直接阻断（`HEAD == snapshot && remote_head != snapshot` 分支），没有恢复路径。

## 补丁内容（`patches/article-archive-issue-7154.diff`）

基线：`grape-dev/grape-skills` 默认分支 `6d89548a0f7f4f3167b692d45821a163c796008f`。

1. **写入侧唯一口径**（四份同源 `git_archive.py`）
   - `DEFAULT_POLICY.label` 由 `topic` 改为 `rel_dir`（未登记 stage 的兜底同步）；
   - `rel_dir` 只取 `archive_rel(tdir)`，删除按 `label`/`scope` 回落 tdir 名的写入分支
     （`scope=stage` 的段位选择语义保留）。
2. **门禁与 manifest 同源**（issue/sre 两份 `article_common.py`）
   - 新增 `archive_prefixes(tdir)` / `archive_prefix(repo, tdir)`：规范 `issue-{N}/{topic}/`
     与旧 `{topic}/` 候选，规范目录存在时优先；
   - `artifact_manifest` 按两份候选前缀取并集，迁移期新旧目录共存时产物清单完整；
   - 门禁匹配抽成 `pr_changes_match_manifest(repo, tdir, pr_files, manifest)`：`actual`
     接受两前缀，`expected` 为清单全集，`qa_required` 命中任一前缀即算齐备；
   - 产物清单为空的提示同步改用生效前缀。
3. **base_sha_mismatch 有界自愈**（四份同源内核）
   - `HEAD == 旧快照 && 远端 tip 已前进`：先 `fetch`，确认成功后再
     `merge --ff-only origin/<branch>`；
   - 快进成功 → 按实际 tip 归档，旧快照写 `base_declared`、`base_degraded=True`；
   - `fetch`/`ff` 失败（远端分叉/本地未推送提交/工作区冲突）→ 保留阻断，并在
     `heal_detail` 留失败原文。
4. **回归用例**（issue/sre 各一份 `tests/test_archive_caliber_issue_7154.py`）
   - 规范布局：manifest 与门禁均为 `issue-{N}/{topic}/`；
   - 旧 `{topic}/` 布局：manifest 可读且门禁通过（修复前 `match=False`，见验证记录）；
   - 新旧目录共存（mixed）：manifest 含两前缀并集，门禁通过；
   - 产物外多余文件：门禁不通过；
   - 内核：qa 归档只落规范路径；远端前进时一次 ff 自愈，`base`=新 tip、`base_declared`=旧快照。

## 影响面与兼容

- 写入侧不再产生旧 `{topic}/` 路径；已有旧布局由门禁/manifest 只读回退，不回写。
- `scope=stage` 的段位选择保持原语义（只归档当前段）。
- 不新增外部依赖，不改变归档根 `.grape/article`。

## 验证

在 `grape-skills@6d89548a` 的可写副本上套用补丁后实测（详见 `patches/verification.txt`）：

- `python3 -m py_compile`：2 份 `article_common.py` + 4 份内核全部通过；
- 新增用例：sre 5/5、issue 4/4 通过（含 mixed 布局）；
- 既有测试：sre 83 passed（连同新增共 88）；
- 修复前 RED（真实 qa/issue 读取路径）：旧 `{topic}/` 布局 `manifest=5`、门禁 `actual=0`、
  `qa_required=5`、`match=False`；修复后同一输入门禁通过。

## 后续

需以 `grape-dev/grape-skills` 为实现仓库重新派发 coding 任务：套用本补丁、运行上述测试并建 PR。
本 PR（`grape-dev/grape`）作为根因与补丁载体同时进入 QA 审查。