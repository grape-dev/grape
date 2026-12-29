# Issue #7600 待决策数值（pending-values）

登记规则：每条记录取值位置（文件:行）、未配置时行为、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

| 环境变量 / 常量 | 位置 | 未配置时行为 | 状态 | 需要的测量依据 |
|---|---|---|---|---|
| `GRAPE_PNPM_CLI_TIMEOUT_SECONDS` | `src/domains/runtime/engine/workspace_cache_env.py` (`_pnpm_cli_timeout`) | `None`：不执行 `pnpm store path` CLI 探活（fail-closed 跳过探测，回退默认 store 口径） | `<undecided: 需要 worker 上 pnpm store path 冷/热启动耗时分布实测来收敛>` | worker 上 `pnpm store path` 冷/热启动耗时（P95/P99）分布：过短→慢盘/冷启动误判超时并静默跳过探活；过长→拉长会话启动装配 |

原 `_PNPM_CLI_TIMEOUT = 5.0` 固定默认值已移除（PR #5257 第2轮架构守护 v3 B2 Critical：
待决策数值不得写成最终值）；改为正数秒的环境变量 `GRAPE_PNPM_CLI_TIMEOUT_SECONDS`，
未配置或非法（非数字 / `<= 0`）时不调用外部探活。取得实测数据后回填本表，并更新
`docs/issue-7600/plan.md` 中的落点说明与代码注释。