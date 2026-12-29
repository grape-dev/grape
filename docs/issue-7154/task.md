# Issue #7154 · 任务拆解

## 已完成

- [x] 复核落点：`grape-dev/grape`（weekly-mys 及其历史）无 `git_archive.py` / `article_common.py`；
      真实实现位于 `grape-dev/grape-skills` 的 article 流水线技能包。
- [x] 确认授权边界：本会话仅授权 `grape-dev/grape`，向 `grape-skills` 推送返回 403。
- [x] 定位两套口径：写入侧 `rel_dir = topic if label/scope ...`，门禁侧 `archive_rel(tdir)`。
- [x] 产出补丁 `patches/article-archive-issue-7154.diff`（写入口径唯一化 + 门禁/manifest 同源 +
      base_sha_mismatch 有界自愈 + 回归用例）。
- [x] 在 `grape-skills@6d89548a` 副本上套用补丁并实测：新增用例 sre 5/5、issue 4/4
      （含 mixed 新旧目录共存）；既有 sre 83 全通过；修复前 RED 已按真实读取路径记录。

## 待后续（重派到 grape-skills 后）

- [ ] 在 `grape-dev/grape-skills` 建 `feat/issue-7154` 分支，套用本补丁。
- [ ] 运行 `patches/verification.txt` 中的编译、用例与既有测试命令。
- [ ] 建 PR（base 为该仓库对应开发基线），交 QA 复审。
- [ ] 合入后在 article 流水线真实 qa/issue 段回归一次 merge gate。