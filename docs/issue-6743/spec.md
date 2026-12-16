# Issue #6743 需求文档（spec）

## 背景

近 24h worker 侧记录 107 次 opencode 非零退出：-15×53 / -9×40（#6674 已覆盖的平台 kill）与
exit=1×14（真实崩溃，stderr 恒空）。真实崩溃与 kill 类在日志形态上几乎一致（"exit=N with empty
stderr"），统计上被淹没；失败归因只剩 1–5 行 stdout 尾部，事后无法复盘。

## 需求（Issue「建议」四项）

1. **证据落盘**：worker 侧对引擎非零退出统一落盘 artifacts，至少含：
   `exit_code`、完整 stderr、stdout 尾部 200 行、opencode 版本与启动参数（argv）。
2. **打点拆分**：`engine_exit_killed`（-9/-15，平台 kill）与 `engine_exit_crash`（其它非零码，
   引擎自身崩溃）分开计数，真实崩溃不再被 kill 稀释。
3. **空 stderr 单独告警**：`exit!=0 且 stderr 为空` 单独告警并保留 session id，便于按 session
   复现；同仓连续出现自动升级 ERROR。
4. **启动健康检查**：引擎适配层一次性健康检查（进程内每 binary 一次），启动即失败提前暴露，
   不等到任务中途以 exit=1 空 stderr 形态死亡。

## 边界

- 不改重试/判死逻辑（session_missing / abrupt_exit / model_retry 既有路径不动）；
- 不引入新的告警中心规则（打点为 prometheus Counter + 结构化日志，告警消费方后续可基于
  `grape_engine_exit_total` / 日志签名 `engine_exit_*` 接入）；
- 与 #6674（静默 kill）、#6614（NO_PROGRESS_REQUEUE）、#6739/#6738（wrapper 传参）、
  #6542（usage 采集）边界不重合。

## 验收口径

- 分类：-9/-15 → killed；其它非零 → crash；0 → 不打点（只重置连续计数）。
- artifacts JSON 含上述五字段，原子写、best-effort 不阻断任务。
- crash 且 stderr 空 → 专用告警行（含 session id）；同仓连续 ≥ 阈值（默认 2，env 可调）→ ERROR。
- 启动健康检查：`<binary> --version` 失败/超时 → ERROR + 提前 done；成功 → 进程内缓存，版本
  随 artifacts 交付。
