# Plan: Issue #3424

## 切片拆解（TDD 红/绿分提交）

### Slice 1: 任务级 env 文件通道核心模块
**新增文件**: `src/domains/runtime/engine/task_env_file.py`
**测试 seam**: 模块公开函数——`is_sensitive_name` / `split_task_env` / `write_task_env_file` /
`register_git_exclude` / `apply_task_env_channel` / `parse_env_lines` / `render_env_lines`

**修改点**:
1. `SENSITIVE_NAME_RE` = `/KEY|PASSWORD|SECRET|TOKEN/i`（**原样复制 dsh 的
   `SENSITIVE_ENV_PATTERN`**，不引入第二套口径）。
2. `split_task_env(env)`：返回 `(plain, sensitive)` 两份拷贝，不改入参；`GRAPE_SESSION_TOKEN`
   保持 env（专属 `GRAPE_AUTH_FILE` 通道，零回归）。
3. `write_task_env_file(cwd, items)`：工位 cwd 下 `.grape-task-<hex>.env`，
   `os.open(..., 0o600)`（O_EXCL，防串任务），内容 `export K='v'`（`shlex.quote`）；
   写 `.git/info/exclude` 通配模式 `.grape-task-*.env`（`git rev-parse --git-path info/exclude`，
   兼容 linked worktree）；cwd 为空时退 `tempfile`（与 `*.tok` 手法一致）。
4. `apply_task_env_channel(env, cwd, items)`：写文件 → 设 `GRAPE_TASK_ENV_FILE`；
   `BASH_ENV` 未被占用时一并指向该文件（技能 bash 自动合并）；写失败 → 值退回 env + 告警，不抛。
5. `parse_env_lines(text)`：与 shell 语义一致的解析（`export K='v'` 行），供 CLI/测试复用。

本模块**不含**清理函数：清理口径统一收口在 `executor._cleanup_session_auth_file`
（显式删本任务文件 + 按 6h 陈旧阈值兜底清扫），模块内再写一份无条件 `glob` 删除会在
共享 cwd 下误删并发任务的活跃文件。

**红测试**: 敏感名分类、文件 0600 + 内容可回读、ignore 模式写入、写失败 fallback。
**绿实现**: 上述模块。

### Slice 2: 引擎适配侧（aishell-dsh prepare_env）
**改动文件**: `src/domains/runtime/agents/aishell_acp.py`
**测试 seam**: `AishellDshACPBackend.prepare_env(env, cwd=..., task_env={...})`

**修改点**:
1. `prepare_env` 增加 `task_env` 形参（默认 `None`）：非空时调 `apply_task_env_channel`，
   写失败只告警并把值退回 env（不阻断执行）。
2. 既有 `GRAPE_SESSION_TOKEN` / `GRAPE_AUTH_FILE` 分支逻辑保持（同文件内既有权重不变），
   仅把 `.git/info/exclude` 的注册手法抽成模块内复用（同一通配一次写、幂等）。
3. 落盘位置、0600、finally 清理语义与 `*.tok` 一律同源。

**红测试**: `prepare_env(env, cwd)` 生成 0600 文件 + `GRAPE_TASK_ENV_FILE` + exclude 含模式。
**绿实现**: prepare_env 扩展。

### Slice 3: 下发侧接线（executor）
**改动文件**: `src/domains/runtime/agents/executor.py`（`_stream_acp`，ACP 引擎统一入口）
**测试 seam**: `_stream_acp` 传入 `env_extra` 后，最终 env 与文件状态

> 注：原计划写的 seam 是 `_stream_aishell_dsh_acp`。base 的 [P0a A3] 已把三份同构
> `_stream_*_acp` 收敛成统一 `_stream_acp`（按 `backend.acp_backend()` 分派）并删掉旧函数，
> 换基后接线点随之迁移——语义不变，落点变。

**修改点**:
1. `env.update(env_extra)` 前先 `split_task_env(env_extra)`：命正则的键不进父环境 env，
   作为 `task_env` 传给 `prepare_env`。分离由引擎自报钩子 `task_env_file_channel` 触发，
   **且要求该引擎确有 `prepare_env`**（否则值既不进 env 也不落文件 = 静默丢失）。
2. `_call_prepare_env` 按签名内省传 `task_env`：老签名后端（codearts/mock）收不到该形参，
   钩子不会整条 TypeError 失效。
3. 清理收口到 `_cleanup_session_auth_file`：本任务文件按显式路径删（且只认本次分离出来
   的路径——前缀 + mtime 不早于任务起点），崩溃残留按 6h 陈旧阈值兜底；同 cwd 并发任务的
   活跃文件不动。
4. 非 aishell-dsh 路径（通用 CLI 路径 / hermes / hwcloud ACP）不动。

**红测试**: 接线用例——`VOD_API_TOKEN` 不出现在子进程 env、`GRAPE_TASK_ENV_FILE` 出现、
生成器耗尽后文件被删除。
**绿实现**: executor 两处改动。

### Slice 4: 自审查 + PR + A2A
- `code-review-and-quality.md` 5 轴 + `pre-pr-release-check.md` 增量检查
- 建 PR（base = `arch-weekly-11`）→ Issue 评论 → A2A QA

## 技能/CLI 读取约定（协议）

```
# 文件（0600，落工位 cwd，任务结束清理）
export VOD_API_TOKEN='vod-token-value...'
export DB_PASSWORD='...'

# 环境变量（不命中 /KEY|PASSWORD|SECRET|TOKEN/i）
GRAPE_TASK_ENV_FILE=/path/to/cwd/.grape-task-1a2b3c4d.env
BASH_ENV=/path/to/cwd/.grape-task-1a2b3c4d.env   # 未被占用时设置 → bash 自动合并
```

- 技能 bash：`. "$GRAPE_TASK_ENV_FILE"`（`BASH_ENV` 已覆盖常规 `bash -c`，显式 source 兜底）；
- grape CLI（`grape-dev/grape-cli`，独立仓库）：`grape_cli/config.py` 按同一协议解析该文件
  并优先于 `os.environ`，与 `GRAPE_AUTH_FILE` 同级；文件缺失 → 原样 fallback env（零回归）。
- 键名非法（非 POSIX 标识符）的行不入文件（无法从 shell 读回），仅告警。