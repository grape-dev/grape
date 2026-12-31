---
name: article-qa
version: 1.0.1
description: |
  文章流水线 QA 段：承接文章生成产物，归档到 `.grape/article` 后以 `done --stage qa` 只创建 PR，
  并交棒 sre 走独立合并门。QA 段严禁合并自产 PR（平台守卫「同一任务不得合并自产 PR」会返回 403）。
  `git_archive` 在源与目标为同一文件（realpath/同 inode）时幂等跳过，修复 `.grape/article` 作 workdir 时的
  `shutil.SameFileError`。
  触发词：article-qa、文章 QA、文章归档、done stage qa、article pipeline。
tools:
  - grape
  - bash
  - python3
---
# 文章流水线 QA（归档 + 建 PR + 交棒合并门）

## 概述

本技能是文章流水线的 QA 棒位：读取文章生成产物 → `git_archive` 归档到 `.grape/article` →
`done --stage qa` **只创建 PR** → A2A 交棒 sre 执行合并与发布。

职责边界：
- QA 只做归档、建 PR、交棒，**不合并 PR**、不发布文章。
- 合并由 sre 棒位在独立事件中执行；平台守卫「同一任务不得合并自产 PR」禁止 QA 合并自己创建的 PR。

## 安全硬约束（必须遵守）

1. 平台操作一律只用 `grape` CLI 与凭据三通道（`GRAPE_AUTH_READY` / `$GRAPE_SESSION_TOKEN` / `$GRAPE_AUTH_FILE`），禁止 curl 直连 VCS API，禁止寻找其他 token。
2. 严禁读取 `data/`、`configs/`、`sessions.db`、`user_accounts` 等平台内部数据。
3. 403/无权限：立即停止该操作并说明「需要管理员/维护者权限」；不换 token、不绕行。
4. token 不写入任何文件、日志或评论。
5. 不在 QA 段执行 `grape git-repo pulls merge`；该动作只允许 sre 棒位执行。

## 环境变量表（平台注入）

| 变量 | 语义 | 用途 |
|------|------|------|
| `GRAPE_SESSION_TOKEN` | 会话 token（`tk_`） | 所有 `grape` 平台操作鉴权；不 printenv、不落盘 |
| `REPO_FULL_NAME` | 仓库全名（`owner/repo`） | 派生 `REPO_OWNER`/`REPO_NAME`；A2A payload `repository` |
| `REPO_OWNER` / `REPO_NAME` | 仓库属主 / 仓库名（派生自 `REPO_FULL_NAME`） | `--owner` / `--repo` 参数 |
| `ISSUE_NUMBER` | 关联 Issue 编号 | `done --issue-number` 与 A2A payload `issue_number` |
| `GRAPE_WORK_BRANCH` | 工作基线分支 | `done --stage qa` 的 `--base`（缺省回落 `weekly-11-zhn`） |
| `ACCOUNT` | 触发人账号（actor，与仓库属主解耦） | A2A payload `account` |
| `GRAPE_SCENE_ID` | 当前场景 ID | 交棒前 `scenes detail` 核验目标节点 |
| `ARTICLE_WORKDIR` / `ARTICLE_BRANCH` / `ARTICLE_TITLE` | 文章目录 / 目标分支 / 标题（可选） | 覆盖 CLI 默认参数 |

派生变量：`REPO_OWNER` = `${REPO_FULL_NAME%/*}`、`REPO_NAME` = `${REPO_FULL_NAME#*/}`。敏感变量（token 类）**不 printenv、不落盘**。

## Prerequisites

```bash
grape --version    # 需 ≥0.3.4（`GRAPE_AUTH_FILE` 支持起点；低版本不要按三态放行，先升级 CLI）
grape refresh
[ "${GRAPE_AUTH_READY:-}" = "1" ] || [ -n "${GRAPE_SESSION_TOKEN:-}" ] || { [ -n "${GRAPE_AUTH_FILE:-}" ] && [ -r "${GRAPE_AUTH_FILE}" ] && [ -s "${GRAPE_AUTH_FILE}" ]; } || { echo "前置检查未通过：GRAPE_AUTH_READY / GRAPE_SESSION_TOKEN / GRAPE_AUTH_FILE 均不可用" >&2; exit 1; }
[[ "${REPO_FULL_NAME:-}" == */* ]] || { echo "前置检查未通过：REPO_FULL_NAME 缺失或非 owner/repo" >&2; exit 1; }
export REPO_OWNER="${REPO_FULL_NAME%/*}"
export REPO_NAME="${REPO_FULL_NAME#*/}"
```

## 处理流程

1. **定位文章产物**：从 A2A payload / Issue 评论读取文章目录与 Spec；缺失则评论询问，不猜测。
2. **归档（幂等）**：执行 `scripts/article_qa_cli.py archive`，把工作目录内容复制到 `.grape/article`。
   源与目标为同一文件（realpath 相同或同 inode）时跳过，不抛 `SameFileError`。
3. **done --stage qa 只建 PR**：执行 `scripts/article_qa_cli.py done --stage qa --workdir {文章目录}`。
   - 先查同 head 分支的 open PR（查重去重，`--per_page 100` 并按 `has_more` 翻页），存在则复用，不重复创建。
   - 仅调用 `grape git-repo pulls create --json ... --json-out`；**不调用任何 merge 命令**。
   - 目标基线为 `weekly-11-zhn`（原 `dev-dzr` 已修正，不回退）。
4. **A2A 交棒 sre**：交棒前先 `grape scenes detail` 核验当前场景含 `sre` 节点，再携带 `pr_number` 与「请走合并门」上下文，由 sre 合并、上传媒体并发布。
5. **评论回帖**：以 `[Article QA Agent]` 开头，写明 PR 编号、归档结果、交棒对象。结论一律走评论，**不改写 Issue 正文与原始描述**（禁止用 `issues update` 回写正文）。
6. **收尾**：`grape tasks complete --json ...` 自报完成，必填 `result_text`/`actions`/`conclusion`/`artifacts`/`issue_summary`/`next_step`/`verdict` 七字段（样例见 runbook Q5）。

## 命令

```bash
# 归档（重复执行幂等）
python3 scripts/article_qa_cli.py archive --workdir .grape/article --repo-root . --json-out

# QA 收尾：只建 PR（--dry-run 仅预览，不产生平台副作用）
python3 scripts/article_qa_cli.py done --stage qa --workdir .grape/article \
  --repo-root . --branch feat/article-{slug} --base weekly-11-zhn \
  --title "docs(article): {标题}" --dry-run --json-out
```

## 参考文档

- [文章 QA runbook](references/article-qa-runbook.md) — 棒位、合并门、归档幂等与平台守卫口径
- [回归用例](scripts/tests/test_article_qa_cli.py) — 同路径跳过 / 不同路径复制 / 重复执行