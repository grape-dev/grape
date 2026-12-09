# Spec：Issue #6034 — atomcode write_file 无法写入 TASK_TMPDIR

> 目标分支：`dev-zj-atomCode` | 开发分支：`feat/issue-6034`

## 目标

atomcode headless 模式下，`write_file` 写平台注入的 `TASK_TMPDIR`
（`/tmp/opencode/<task>`）被 fs world fence 拒绝（`outside the world's root`）。
在 Grape 适配层把会话临时目录收敛到工作区内受控目录 `<workspace>/.tmp`，
消除该可恢复工具错误，同时**不放宽**工作区外任意写入。

## 根因

- atomcode 的 fs world 以子进程 cwd（工位）为可写根；fence 拒绝根外路径。
- 平台按 Issue #2225 向所有引擎注入 `TASK_TMPDIR`/`SESSION_DIR`
  （`/tmp/opencode/<task>`，worker 临时根），该路径必然在工位之外。
- Grape 适配层此前未处理两者关系 → 任务内每个临时文件写入都失败一轮。

## 范围

### In
- `src/domains/runtime/engine/atomcode.py`：新增 `fence_safe_tmpdir()` 与
  `AtomCodeRuntime.prepare_env()`，把会话临时目录映射进 `<workspace>/.tmp`。
- 环境注入链路：executor 的 `prepare_env` 钩子（env_extra 合并之后）自动生效。
- 交付排除：`.gitignore` 增加 `.tmp/`。
- 文档：`help/usage/agent-environment-variables.md` 补充 atomcode 口径。
- 回归测试：`tests/runtime/test_atomcode_runtime.py`。

### Out
- 不改 #6017 的平台目录创建/可写逻辑。
- 不改上游 atomcode crate（`also_writable` 作为上游单独增强跟踪）。
- 不放宽工作区外任意写入。

## 实现规则

| 场景 | 行为 |
|------|------|
| 未声明 `TASK_TMPDIR`/`SESSION_DIR` | 补 `<cwd>/.tmp` |
| 已声明且在工位内 | 原样保留 |
| 已声明且在工位外 | 改写为 `<cwd>/.tmp`，原值留 `GRAPE_ATOMCODE_TMPDIR_ORIGINAL` |
| cwd 不存在 / 目录创建或写探针失败 | 不改 env（fail-open 回旧行为） |

## 验收标准

- [x] `write_file` 写会话临时目录不再报 `outside the world's root`（env 指向工位内）。
- [x] 临时产物不进入提交（`.tmp/` 被 `.gitignore` 排除）。
- [x] 工作区外非临时路径仍被拒绝（fence 未放宽，适配层只改两把会话临时目录键）。
- [x] 新增回归测试覆盖「TASK_TMPDIR 在工作区外且已存在」。
- [x] 现有测试全部通过（`test_atomcode_runtime.py` 无新增失败）。