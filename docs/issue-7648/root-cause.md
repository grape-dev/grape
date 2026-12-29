# Issue #7648 · 归档同源拷贝崩溃根因（跨仓定位）

> This doc contains no real IP, domain, password, account or token.

## 结论

本仓（基线 `weekly-mys`）不存在 Issue 指认的 `scripts/_handoff_kernel/git_archive.py`：
`git ls-files` 与 `git log --all -- '*_handoff_kernel*' '*git_archive.py'` 均无匹配。

交接归档内核的实体位于技能源仓 `grape-skills`，单一真源为
`.grape/skills/_shared/article-handoff/lib/git_archive.py`。以下技能包内的
`grape/scripts/_handoff_kernel/git_archive.py` 是 `python3 scripts/sync-handoff.py`
生成的副本（文件首行标记 `# GENERATED — 禁止手改`），不可手改：

- `skills/issue/feedback-loop/article-issue/grape/scripts/_handoff_kernel/git_archive.py`
- `skills/coding/content-generation/article-coding/grape/scripts/_handoff_kernel/git_archive.py`
- `skills/sre/app-release/article-sre/grape/scripts/_handoff_kernel/git_archive.py`
- `skills/vod/feedback-loop/article-vod/grape/scripts/_handoff_kernel/git_archive.py`

`skills/qa/code-quality/article-qa` 当前不提供 `grape/scripts/_handoff_kernel`，只提供
`scripts/article_qa_cli.py`，其中 `git_archive()` 通过 `_same_file(src, dst)` 短路同源拷贝。
因此 `article-qa` 的 `done --stage qa` 路径不经过上述内核；内核同源自拷贝缺陷影响的是加载
`_handoff_kernel` 的 article-issue / article-coding / article-sre / article-vod 包
（各包 `scripts/article_common.py` 的 `archive_to_git()` 转调内核 `git_archive()`）。

## 根因

内核 `ARCHIVE_POLICY` 对 `issue` / `coding` / `qa` 的 `safe_copy` 为 `False`
（`vod` / `sre` 为 `True`）。当 `tdir` 已是规范归档目录
`{repo}/.grape/article/issue-{N}/{topic}` 时：

```
archive_rel(tdir) = issue-{N}/{topic}
dest = {repo}/.grape/article/issue-{N}/{topic} == tdir
```

内核 `git_archive()` 在 `pol["safe_copy"]` 为假时，文件拷贝与 `state.json` 拷贝直接调用
`shutil.copy2(src, dst)`。源与目标同路径时 `shutil.copy2` 抛 `shutil.SameFileError`，
`done --stage qa` 中断。内核 `safe_copy2()` 已含同源跳过与 `SameFileError` 兜底，但
`safe_copy=False` 的分支绕过了它；各包内联回退实现在 `safe_copy=False` 时同样直调
`shutil.copy2`。

## 复现证据（技能源仓 `grape-skills`）

在临时 git 仓库中用 article-issue 包内的生成内核调用 `git_archive(tdir, "qa", prep)`，
其中 `tdir = <repo>/.grape/article/issue-7648/topic`。该调用验证内核在 `qa` 策略
（`safe_copy=False`）下的同源自拷贝缺陷，不代表 `article-qa` CLI 路径（其不加载该内核）：

```
tdir = <repo>/.grape/article/issue-7648/topic
archive_rel = issue-7648/topic
dest == tdir : True
qa policy    : {'scope': 'all', 'safe_copy': False, 'label': 'rel_dir', 'archive_dir': '.grape/article'}
RAISED: SameFileError <repo>/.grape/article/issue-7648/topic/qa/analysis.md and
<repo>/.grape/article/issue-7648/topic/qa/analysis.md are the same file
```

## 本仓（`grape`）无需代码改动

`.grape/skills/qa/code-quality/article-qa/scripts/article_qa_cli.py` 是与上述内核不同的
另一套实现：其 `git_archive()` 通过 `_same_file(src, dst)` 对同路径/同 inode 幂等跳过。
现有 `.grape/skills/qa/code-quality/article-qa/scripts/tests/test_article_qa_cli.py`
已覆盖同文件、同 inode、同目录与 `done --stage qa`。Issue 中的 `SameFileError` 在本仓该
文件不可复现。

## 修复落点（技能源仓 `grape-skills`）

1. 修改单一真源 `.grape/skills/_shared/article-handoff/lib/git_archive.py`：在
   `git_archive()` 中，无论 `ARCHIVE_POLICY` 的 `safe_copy` 取值，文件与 `state.json`
   均走 `safe_copy2()`（或在 `shutil.copy2` 前判 `same_file(src, dst)` 跳过）。
2. 执行 `python3 scripts/sync-handoff.py` 再生各技能包的
   `grape/scripts/_handoff_kernel/git_archive.py`（article-issue / article-coding /
   article-sre / article-vod）并提交生成结果，不手改生成副本。
3. 同步各技能包 `scripts/article_common.py` 的内联回退 `git_archive()`（不在
   `grape/scripts/`）：article-issue、article-coding、article-vod 的 `safe_copy=False`
   分支直调 `shutil.copy2`，需改为同源跳过；article-sre 的内联分支已走 `safe_copy2()`。
4. 补 `workdir == dest` 回归用例覆盖 `done` 幂等成功。