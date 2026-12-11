# Issue #5993 待决策数值（pending-values）

落地来源：平台架构报告 B2-2（新增门禁阈值无源）。
登记规则：每条记录取值位置（文件:行）、当前状态、定案所需证据、影响面；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `NEW_FILE_LIMIT`（`scripts/check_change_size.py`，定义处，env
  `GRAPE_CHANGE_SIZE_NEW_FILE_LIMIT` 或 `--new-file-limit` 可覆盖）：
  <undecided: 需要单个新增文件行数上限的生产实测（审查负担与拆批成本）>。
  当前状态：未配置时为 `None`——对应「单个新增文件过大」检查不启用、不硬拦。
  影响面：改动规模门禁（`scripts/check-all.sh` / CI）对新增文件体积默认只放行。

- `TOTAL_LIMIT`（`scripts/check_change_size.py`，定义处，env
  `GRAPE_CHANGE_SIZE_TOTAL_LIMIT` 或 `--total-limit` 可覆盖）：
  <undecided: 需要单次 diff 总改动（新增 + 删除）上限的生产实测（审查负担与
  拆批成本）>。
  当前状态：未配置时为 `None`——对应「总改动过大」检查不启用、不硬拦。
  影响面：改动规模门禁对单次 diff 总量默认只放行。

定案后本条改为定案记录，代码注释同步移除 `<undecided: …>` 占位。