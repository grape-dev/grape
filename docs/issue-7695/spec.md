# Issue #7695 需求文档

## 目标

工作节点隔离运行时装配中，测试进程的 PID namespace 与 `/proc` 挂载视图保持一致：
`getpid()`、`/proc/self`、`/proc/<pid>/stat` 编号同源，父进程可按子进程 PID 读取
`/proc/<pid>/stat`；worker 启动自检识别不一致并 fail-fast 或显式标注降级。

## 现状

隔离装配（`build_bwrap_cmd`，`--unshare-all` 建 PID namespace 后 `--proc /proc` 挂载）
缺少装配一致性自检；若环境/装配漂移导致 procfs 与 PID namespace 不同源，进程锁、
重启判活用例静默失真（存活子进程 stat 不可见）。

## 期望行为

- 隔离测试进程的 bwrap 装配显式建立 PID namespace 并挂载对应 procfs，不被宿主 bind 覆盖。
- worker 启动时在真实隔离装配内运行探针：核验 `getpid()` 与 `/proc/self` 一致、
  父进程可读存活子进程 `/proc/<pid>/stat`、进程锁竞争与按记录 PID 的重启判活可验证。
- 自检不一致时：`strict` fail-fast；`degrade`（默认）写显式降级标记与告警；`off` 关闭。

## 验收标准

- [ ] 隔离测试中 `getpid()` 与 `/proc/self` 中的进程编号一致
- [ ] 父进程可依据子进程 PID 读取 `/proc/<pid>/stat`
- [ ] 进程锁、重启两类隔离用例可正常通过验证
- [ ] 启动自检在 PID 与 `/proc` 视图不一致时 fail-fast 或明确标注能力降级
- [ ] 所有现有测试通过，新增测试覆盖新能力
