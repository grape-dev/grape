# Article QA Runbook

Issue #13445：文章流水线 QA 段只建 PR，不合并自产 PR；`git_archive` 同路径幂等跳过。

## 1. 棒位与交接

```
文章生成（coding） → A2A → article-qa（本技能：归档 → 建 PR → 交棒）
  → A2A → sre（独立合并门：合并 PR → 上传媒体 → 发布文章）
```

- **QA 棒位**：归档文章产物、创建 PR、写 `[Article QA Agent]` 评论、A2A 交棒 sre。
- **sre 棒位**：在独立任务/事件中执行合并与发布；合并动作只能由 sre 发起。
- **禁止同棒位回头合并**：QA 创建 PR 后不得在同一任务里调用合并接口。

## 2. 平台守卫口径（必读）

平台守卫规则为「同一任务不得合并自产 PR」。QA 段自建 PR 后立即调用
`grape git-repo pulls merge` 必然命中该守卫并返回 **403**，属预期行为，不是权限配置错误。

因此本技能的 `done --stage qa` 只执行：

1. 检查同 head 分支的 open PR（有则复用）；
2. 调用 `grape git-repo pulls create` 创建/复用 PR；
3. 输出交棒 sre 的上下文。

**任何情况下不得**在 `done --stage qa` 之后追加 `pulls merge`。该动作由 sre 棒位在独立合并门中执行，
与 QA 棒位分离，从而不触发「同一任务不得合并自产 PR」。

## 3. 归档语义（git_archive）

`scripts/article_qa_cli.py archive` 将 `--workdir` 内容复制到 `--archive-dir`（默认
`{repo-root}/.grape/article`）。

判定顺序：

1. 源与目标 `realpath` 相同 → `skipped`（幂等）。
2. `os.path.samefile(src, dst)` 为真（同 inode，含硬链接/符号链接指向同一文件）→ `skipped`。
3. 目录复制时，逐文件比对目标，已存在且同 inode 的文件跳过；其余复制。
4. 目标目录位于源目录内部时排除该子树，避免自递归。

因此 `--workdir .grape/article`（归档目录即工作目录）不会抛 `shutil.SameFileError`，
重复执行也不会报错。

## 4. 执行步骤

### Q1 前置检查

```bash
grape --version
grape refresh
[ "${GRAPE_AUTH_READY:-}" = "1" ] || [ -n "${GRAPE_SESSION_TOKEN:-}" ] || { [ -n "${GRAPE_AUTH_FILE:-}" ] && [ -r "${GRAPE_AUTH_FILE}" ] && [ -s "${GRAPE_AUTH_FILE}" ]; } || { echo "前置检查未通过：GRAPE_AUTH_READY / GRAPE_SESSION_TOKEN / GRAPE_AUTH_FILE 均不可用" >&2; exit 1; }
[[ "${REPO_FULL_NAME:-}" == */* ]] || { echo "前置检查未通过：REPO_FULL_NAME 缺失或非 owner/repo" >&2; exit 1; }
export REPO_OWNER="${REPO_FULL_NAME%/*}"
export REPO_NAME="${REPO_FULL_NAME#*/}"
```

变量语义见 `SKILL.md`「环境变量表」：`GRAPE_SESSION_TOKEN`（鉴权）、`REPO_FULL_NAME`（仓库全名）、
`ISSUE_NUMBER`（关联单）、`GRAPE_WORK_BRANCH`（基线，缺省 `weekly-11-zhn`）、`ACCOUNT`（触发人）、
`GRAPE_SCENE_ID`（当前场景，交棒核验用）。

### Q2 归档文章产物

```bash
python3 scripts/article_qa_cli.py archive \
  --workdir "${ARTICLE_WORKDIR:-.grape/article}" \
  --repo-root . --json-out
```

输出字段：`copied` / `skipped` / `dst` / `action`。`action=skipped` 表示同路径或已归档完成。

### Q3 done --stage qa（只建 PR）

前置约定：`{branch}` 及 `.grape/article` 归档产物由上游 coding 已 `git add/commit/push` 到远端；
本技能只创建 PR，不代替上游推送分支内容（否则 `pulls create` 的 head 不存在或 PR 为空）。

先预览，确认命令计划中只有 `pulls list` 与 `pulls create`，没有 `pulls merge`。
创建前对同 head 分支 open PR 查重去重（`--per_page 100` 并按 `has_more` 翻页）：命中即复用，不重复创建。

```bash
python3 scripts/article_qa_cli.py done --stage qa \
  --workdir "${ARTICLE_WORKDIR:-.grape/article}" \
  --repo-root . \
  --branch "${ARTICLE_BRANCH:-feat/article-publish}" \
  --base "${GRAPE_WORK_BRANCH:-weekly-11-zhn}" \
  --title "docs(article): ${ARTICLE_TITLE:-article update}" \
  --dry-run --json-out
```

执行：

```bash
python3 scripts/article_qa_cli.py done --stage qa \
  --workdir "${ARTICLE_WORKDIR:-.grape/article}" \
  --repo-root . \
  --branch "${ARTICLE_BRANCH:-feat/article-publish}" \
  --base "${GRAPE_WORK_BRANCH:-weekly-11-zhn}" \
  --title "docs(article): ${ARTICLE_TITLE:-article update}" \
  --json-out
```

脚本内部创建 PR 的等价命令（供核对，不单独抄跑）：

```bash
grape git-repo pulls create --owner "$REPO_OWNER" --repo "$REPO_NAME" \
  --json '{"title":"docs(article): {标题}","head":"feat/article-{slug}","base":"weekly-11-zhn","related_issue_nums":[{issue}],"prune_source_branch":true}' \
  --json-out
```

### Q4 A2A 交棒 sre

交棒前先核验当前场景节点，再校验 payload：

1. **场景节点核验**（防 `skipped=target_scene_missing_node`）：
   ```bash
   SCENE_NODES="$(grape scenes detail --scene_id "$GRAPE_SCENE_ID" --repo "$REPO_FULL_NAME" --json-out)"
   echo "$SCENE_NODES"   # nodes[] 取 .tag（缺省回落 .skill），须含 sre
   ```
   解析 `nodes[].tag`（无则回落 `.skill`）集合，命中 `sre` 才可交棒；未命中即停止并说明「当前场景无 sre 节点」。
   `scenes detail` 返回 404/取数失败属**取数失败**（非「无节点」）——停止交棒并留痕原文，不得静默跳过或当作已交棒。
2. **payload 校验**：`resolvable` 判定目标 Agent 可解析，`scope_check` 判定仓库作用域一致；
   任一不通过即停止交棒并说明原因。

```bash
grape a2a handoff --json '{"agent":"sre","payload":{"repository":"'"$REPO_FULL_NAME"'","account":"'"$ACCOUNT"'","issue_number":'"$ISSUE_NUMBER"',"pr_number":{PR},"context":"[Article QA Agent] 文章已归档并创建 PR #{PR}。QA 不合并自产 PR，请 sre 在独立合并门中合并后上传媒体并发布。"},"allow_queue":true,"queue":true}'
```

### Q5 评论与收尾

- 评论前缀 `[Article QA Agent]`，写明归档结果、PR 编号、已交棒 sre。结论一律走评论，**不改写 Issue 正文与原始描述**（禁止用 `issues update` 回写正文）。
- 收尾使用 `grape tasks complete` 自报完成，结构化请求体必填七字段（含 `verdict`，真实填充，非占位）：

```bash
grape tasks complete --json '{
  "result_text":    "结论：文章已归档，PR #{PR} 已创建并交棒 sre 合并门",
  "actions":        ["归档: {copied/skipped}", "建 PR: #{PR}（{created/reused}）", "场景核验: sre 节点命中", "A2A: sre 合并门"],
  "conclusion":     "article-qa done 完成：PR #{PR} 只建不合并，已交棒 sre",
  "artifacts":      ["PR #{PR}", ".grape/article 归档", "A2A handoff to sre"],
  "issue_summary":  "article-qa 归档并创建 PR #{PR}，不合并自产 PR，已交棒 sre 合并门",
  "next_step":      "a2a_sre",
  "verdict":        "pass"
}'
```

> ⚠️ 结束信号：`tasks complete` 成功后立即结束；A2A 交棒成功 ≠ 任务结束，结构化字段必须真实填充。

## 5. 失败处理

| 现象 | 处理 |
|------|------|
| `pulls create` 403 | 停止，说明需要维护者权限；不换 token、不绕行 |
| PR 已存在同 head | 复用已有 PR，不重复创建 |
| 归档输出 `shutil.SameFileError` | 属回归；确认 `git_archive` 同路径/同 inode 判定未丢失 |
| 误调用 `pulls merge` 返回 403 | 预期守卫；删除该调用，交棒 sre |