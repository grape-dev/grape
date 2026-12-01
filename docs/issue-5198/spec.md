# Issue #5198 — 会话 worktree gitdir 只读与 GRAPE_GIT_WRITABLE 信号失真修复

目标分支：`weekly-mys`

## 目标

消除「声明可写、实际 EROFS」的半可用态：会话 worktree 的 gitdir 要么实际可写并支撑本地
commit/push，要么被确定性标注只读并给出可用兜底交付通道。

## 范围

- 写探测（`repogit.probe_git_write`）覆盖 git 元数据真实写路径：`index.lock`、`refs/`、
  `FETCH_HEAD` 同目录临时文件；只读原因用 errno（EROFS/EACCES/EPERM）归类。
- 可写性事实唯一来源为底层探针；`GRAPE_GIT_WRITABLE` / `GRAPE_GIT_READONLY` 由探针结果
  派生，禁止以「工作区可写」推断 git 可写。
- 就地迁移失败（worktree 本身不可写）时，提供任务私有可写 clone 兜底：与 worktree 同父级、
  origin 指回真实远端、凭据沿用既有注入通道，可通过 `GRAPE_GIT_DELIVERY_CLONE` 识别。
- 保持 AGENTS.md 第 1/3/4 节：工位时序、workspace 缺失 fail-closed、只读判定与降级。

## 不涉及

- 技能文档层面的绕道说明（#4675/#5176 叙述）。
- worktree 锁残留自愈（#5173）。
- 工作区基线分支解析（#5180）。

## 验收

- 可写 worktree 内 add/commit/fetch/push 全链路可用。
- gitdir 不可写时 `GRAPE_GIT_WRITABLE=false` 且 `GRAPE_GIT_READONLY=true`，交办上下文显式标注。
- 只读场景存在任务私有可写 clone 兜底。
- 回归覆盖 #4675/#5176/#4800 同族现象，新增「工作区可写 + gitdir 只读」错配用例。