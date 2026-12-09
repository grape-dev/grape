# Issue #2136 待决策数值（pending-values）

落地来源：MR !3485 架构守护第 1 轮 B2（Medium）超时数值 env 化 + 登记。
登记规则：每条记录取值位置（文件:函数）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- submodule status / deinit 的 git 超时 `120s`（`src/domains/runtime/engine/repogit.py`
  `_git_timeout_seconds`，env `REPOGIT_GIT_TIMEOUT_SECONDS` 可覆盖，作用于
  `workspace_submodule_status` 与 `workspace_submodule_apply` 的 deinit 分支）：
  <undecided: 需要大仓（多 submodule）status/deinit 的 p99 耗时实测来收敛
  （过大拖慢工位初始化，过小误杀慢仓）>。当前 120s 为临时工作值。

同函数内 `submodule update --init --recursive` 的 `600s`、文件读取的 `30s` 沿用
各自实现原有取值，未在本轮 B2 范围内（MR !3485 B2 仅点名两处 120s）。
