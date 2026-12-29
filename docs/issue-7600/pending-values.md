# Issue #7600 待决策数值（pending-values）

登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `_PNPM_CLI_TIMEOUT = 5.0`（`src/domains/runtime/engine/workspace_cache_env.py`，
  `pnpm store path` 启动探活 subprocess 超时，无 env 覆盖，改值须发版）：
  <undecided: 需要 worker 上 `pnpm store path` 冷/热启动耗时（P95/P99）分布实测来收敛
  （过短→慢盘/冷启动误判超时并静默跳过探活，过长→拉长会话启动装配）>。
  当前 5.0 为临时工作值。