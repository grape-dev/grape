# Spec: Issue #3424 — 任务级 env 文件通道（GRAPE_AUTH_FILE 手法泛化）

## Objective

把既有 `GRAPE_AUTH_FILE`（会话凭据文件旁路）手法泛化为**通用任务级 env 文件通道**
（`GRAPE_TASK_ENV_FILE`）：平台下发时把命中 dsh 清洗正则 `/KEY|PASSWORD|SECRET|TOKEN/i`
的任务级变量写入 0600 文件并从 env 剔除，读取侧先合并文件再读 env。

## Root Cause（Issue §2 复核）

1. 清洗方是 dsh 框架 `@deepseek-ai/dsh-subprocess` 的 `scrubbedParentEnv()`，删除父进程
   env 中名字匹配 `/KEY|PASSWORD|SECRET|TOKEN/i`（以及所有 `DSH_*`）的变量后再生子进程；
2. grape 把任务级变量放进 aishell 进程自身的父环境（`executor.py` `env.update(env_extra)`），
   对 dsh 而言属 ambient 层（不是 spawn spec 的 explicit env 层）→ 命中即被抹；
3. 既有旁路只覆盖 `GRAPE_SESSION_TOKEN`（`GRAPE_AUTH_FILE`），场景自定义变量无等价通道
   → `VOD_API_TOKEN` 读空 → 技能整步跳过 → 流水线末节点自动结单（#3347/#3385/#3386/
   #3387/#3390/#3394 实证）。

dsh 的清洗是安全边界（模型凭据不得隐式泄漏给 bash 工具），**本单不改它**。

## Scope

### In Scope

1. 下发侧（`src/domains/runtime/agents/executor.py`，aishell-dsh ACP 入口）：`env_extra` 中
   命中正则的键与其余键分离，命中者不并入父环境 env，改由任务级 env 文件下发。
2. 引擎适配侧（`src/domains/runtime/agents/aishell_acp.py` `prepare_env`）：复用
   `GRAPE_AUTH_FILE` 落盘手法——工位 cwd、权限 0600、`.git/info/exclude` 通配忽略、
   任务结束 `finally` 收口清理（显式删本任务文件 + 崩溃残留按陈旧阈值兜底）、写失败不阻断（退回 env 兜底）。
3. 读取约定（文件格式 + 合并入口）：
   - 文件为 POSIX 可 source 的 `export KEY='value'` 行（`shlex.quote` 值）；
   - `GRAPE_TASK_ENV_FILE` 指向该文件（变量名不命中清洗正则）；
   - `BASH_ENV` 一并指向该文件（未设置时），使技能 bash 侧**自动**先合并文件，
     技能无需改动即可读到原被清洗的变量；
   - `parse_env_lines()` 提供与 shell 语义一致的 Python/CLI 解析入口，供 grape CLI
     （`grape_cli/config.py`，独立仓库）后续按同一协议读取。
4. 测试：新增覆盖敏感名剔除、文件生成与权限、ignore 模式、读取合并顺序、清理与
   文件缺失 fallback。

### Out of Scope

- 不修改 dsh / `@deepseek-ai/dsh-subprocess` 的清洗规则（`scrubbedParentEnv` 安全边界保持原样）。
- 不做方向 B（上游 ACP explicit env 层）、C（改名规避）、D（调度到不清洗引擎规避）。
- 不处理 `DSH_*` 变量的清洗（仅记录影响面）。
- 不改动 `GRAPE_AUTH_FILE` / `GRAPE_SESSION_TOKEN` 既有链路（零回归）。
- 不改动 grape-cli 仓库（`grape-dev/grape-cli` 不在本流水线基线上，协议与解析入口在此定义，
  CLI 侧合并按同一协议另行落地）。
- 不改动非 dsh 家族引擎（hermes / opencode / codearts / hwcloud）的 env 下发行为。

## Key Design Decisions

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 修复方向 | A 通用文件通道 / B 上游 explicit env / C 改名 / D 换引擎 | A | 治本、仓库内可控、手法已实证 |
| 文件落盘位置 | /tmp / 工位 cwd | 工位 cwd | bwrap 沙箱 `/tmp` 为私有 tmpfs，沙箱外写 /tmp 沙箱内不可见（9465a70fa 实证） |
| 文件格式 | JSON / 键值行 | POSIX 键值行（`export K='v'`） | 技能 bash 侧 `. "$GRAPE_TASK_ENV_FILE"` 即可合并，无需 python/jq；值与现有 `*.tok` 手法同库 |
| 生效范围 | 全部引擎 / 仅 dsh 家族 | 仅 aishell-dsh（dsh 家族） | 其他引擎不做清洗，剔除会改变既有行为（验收第 3 条零回归） |
| `GRAPE_SESSION_TOKEN` | 并入通用文件 / 保持专属通道 | 保持 `GRAPE_AUTH_FILE` 专属通道并从通用文件分离 | CLI 已优先读该文件；并入通用文件会让既有链路读空 |
| 自动合并 | 仅约定 source / 追加 `BASH_ENV` | 两者都给 | `BASH_ENV` 名称不命中正则，技能 bash 无需改动即可读值；显式 source 作为跨 shell 兜底 |
| 写失败 | 阻断 / 降级 | 降级（值退回 env，只告警） | 与 `GRAPE_AUTH_FILE` 手法一致：通道失败不得让任务执行失败 |

## Acceptance Criteria

- [ ] aishell-dsh 上同类转交任务 `VOD_API_TOKEN` 可取值（`GRAPE_TASK_ENV_FILE` 指向的文件
      可读、`BASH_ENV` 自动合并），Step 4b 不再因"未注入"跳过。
- [ ] 文件通道落工位 cwd、权限 0600、`.git/info/exclude` 含 `.grape-task-*.env`，
      任务结束文件被清理（含异常/超时路径的陈旧阈值兜底清扫），bwrap 沙箱内可见。
- [ ] `GRAPE_SESSION_TOKEN` 既有链路零回归（`GRAPE_AUTH_FILE` 逻辑不变；文件缺失时 fallback 到 env）。
- [ ] 不修改 dsh 的清洗规则；非 dsh 引擎 env 下发行为不变。
- [ ] 所有现有测试通过；新增测试覆盖：敏感名剔除、文件生成与权限、读取合并顺序、
      清理与文件缺失 fallback。

## Risks & Mitigations

| Risk | Impact | Mitigation |
|------|--------|------------|
| 名义上绕过 dsh 安全边界 | Med | 变量仍不进子进程 env；文件 0600、落工位 cwd、任务结束清理、git ignore，仅定向给本任务 |
| 落 cwd 被 `git add -A` 提交 | Med | `.git/info/exclude` 通配忽略 + 任务结束按路径清理（残留按 6h 陈旧阈值兜底）双保险（沿用 `.grape-sess-*.tok` 手法） |
| 误剔非敏感变量 | Low | 仅命中 `/KEY|PASSWORD|SECRET|TOKEN/i` 的键走文件通道。**正则刻意与 dsh `scrubbedParentEnv()` 逐字一致**：改宽（加词边界/白名单）就会出现「平台以为没命中→留在 env→dsh 照洗」的静默丢值，因此 `MONKEY_*`、`TOKENIZERS_PARALLELISM` 之类名字被连带移入文件是设计上的既定取舍，读侧统一按文件合并即可 |
| 归档快照可能带走 env 文件 | Low | 已知缝隙：`worktree_guard._SNAPSHOT_EXCLUDE_SUFFIXES` 只排 `.pyc/.so` 等，`.grape-task-*.env` 不在其中。真正泄漏需同时满足「exclude 注册失败」+「任务被 SIGKILL 未执行 finally」，与既有 `.grape-sess-*.tok` 的残留在同一条缝隙上；本单不扩 base 代码，靠 exclude 注册 + 收尾清理兜底，后续如需收口另立单在 worktree_guard 层加前缀排除 |
| 技能仍直读 env（未 source） | Med | `BASH_ENV` 让 bash 侧自动合并；文档固化约定；验收含实证单实测 |