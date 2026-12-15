# worker_retire / issue #4347 — 待决策数值

## `GRAPE_WORKER_RETIRE_SYSTEMCTL_TIMEOUT`（默认 30s）

- 位置：`src/domains/runtime/engine/worker_retire.py` `retire_unit()`（systemctl disable --now 子进程超时）
- 状态：<undecided: 本机 `systemctl disable --now` 对不存在单元的往返 <1s；带 ExecStop 的真实单元最坏耗时未实测（systemd 默认 TimeoutStopSec=90s 仅约束 stop 阶段）。占位 30s，env `GRAPE_WORKER_RETIRE_SYSTEMCTL_TIMEOUT` 可覆盖>
- 需要：退役目标型主机上 `systemctl disable --now <真实 unit>` 最坏耗时实测（含 ExecStop 链）后落定常量
- 为什么现值可用：超时命中即判失败并落「运维手动停」路径（ERROR 日志），不是静默成功；实际风险仅是慢单元上自退役判负、仍需手动停一次
