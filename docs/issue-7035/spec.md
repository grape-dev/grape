# Spec — Issue #7035 技能物化落盘不污染工作树

## 目标

技能物化（`grape refresh` / 技能同步 / 任务派发）的落盘位置不再让 git 工作区变脏：
干净工作区物化后 `git status --porcelain` 无新增改动，`rebase` 可直接执行，物化
产物不进入任何提交。

## 范围

- 物化目标目录的解析与落盘裁决（`agents/materializer/skill.py`、`sink_cloud.py`）。
- 目标位于工作树内且会被跟踪时的改道（`.grape/runtime-skills`）+ `info/exclude` 登记。
- 物化后自检：`git status --porcelain -- <物化目录>` 为空；非空时仅清理本次写入清单内的未跟踪产物，其余未跟踪条目与已跟踪改动保留并记 WARNING；未检查/异常按 `clean=False, checked=False` 返回。
- 仓库根 `.gitignore` 与会话工作区 `info/exclude` 的 `.grape/skills` 白名单口径一致（复用既有 `.gitignore`，本 PR 不修改该文件）。

不在范围：技能内容/版本/场景绑定的分发逻辑；物化失败与缺 references 的既有缺陷。

## 落盘裁决

| 目标形态 | 裁决 |
|---|---|
| 工作树外 | 原样落盘 |
| 工作树内、git 已忽略且无已跟踪文件 | 原样落盘 |
| 工作树内、含已跟踪文件或会被跟踪 | 改道 `<worktree>/.grape/runtime-skills` 并登记 `info/exclude` |

`{{SKILL_DIR}}` 与写入端取同一裁决结果，避免占位符指向未写入目录。

## 白名单口径

`.grape/skills` 下随仓分发的资产目录为 `dev-workflow`、`org`、`qa`；其余目录属运行时
物化产物。仓库根 `.gitignore` 与会话工作区 `info/exclude` 采用同一口径。

## 验收

- 干净工作区物化后 `git status --porcelain` 无新增改动；
- `git rebase --exec ...` 可直接执行，无需 stash；
- 已跟踪的 `.grape/skills` 文件不被物化覆盖；
- 物化产物不出现在提交 diff；
- 受跟踪目标走改道分支；
- 现有测试通过，新增用例覆盖「受跟踪 / 未跟踪 / 工作树外」与自检分支。
