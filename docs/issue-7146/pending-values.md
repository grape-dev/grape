# Issue #7146 待决策数值（pending-values）

落地来源：MR !4413 架构守护 B2（Critical）整改——审查发现
`src/domains/runtime/engine/session_tmpdir.py` 空间预检阈值
（512 MiB / 95%）无数值五源出处，按仓库约定（先例：MR !4337，
docs/issue-7397/pending-values.md）补五源注释 + `<undecided: …>` 占位
并在此登记；命名常量与 env 覆盖
（`GRAPE_SESSION_TMPDIR_MIN_FREE_MB` / `GRAPE_SESSION_TMPDIR_MAX_USED_PCT`）
随 Issue #7146 已有。定案后回填代码注释与本文件，同时移除占位标记。

## 待决策数值

- `DEFAULT_MIN_FREE_MB = 512`（session_tmpdir.py，单会话最低剩余空间，
  env `GRAPE_SESSION_TMPDIR_MIN_FREE_MB` 可覆盖，默认保留现值 512）：
  <undecided: 需要会话暂存目录实际写入量分布（p95）与各机型宿主盘
  可用量实测来收敛（阈值须大于单会话写入峰值且远小于宿主盘可用；
  过高使大容量机型频繁回退，过低接近满盘仍照常注入）>。
  当前 512 为临时工作值（量级=节点级 claim 磁盘守卫 2 GiB 的 1/4，
  Issue #4374 口径）。

- `DEFAULT_MAX_USED_PCT = 95.0`（session_tmpdir.py，占用率上限，
  env `GRAPE_SESSION_TMPDIR_MAX_USED_PCT` 可覆盖（>100 按 100 封顶），
  默认保留现值 95）：
  <undecided: 需要宿主盘容量分布与会话写入峰值实测来收敛>。
  当前 95.0 为临时工作值（口径=deploy/alerts.yml Issue #4374 节点根分区
  95% critical 水位；Linux ext4 默认保留 5% 块同向支撑）。
