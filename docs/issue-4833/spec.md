# Spec: Issue #4833 — step/{stage}/run 子进程随 API 重启被杀且无落盘

> Target Branch: weekly-mys
> 来源：Issue [issue agent] Spec 评论（评级 ready），本文件为仓内存档同步。

## Objective
- 要构建什么：使 `step/{stage}/run` 启动的 `run_analysis` 子进程在 workflow API
  重启时不被连带杀死；异常退出时状态与产物可判定，不静默丢失。
- 为什么：agent 侧仅靠 `meta.json` 缺失才发现失败，造成产物丢失与无谓重试，
  影响流水线可靠性。
- 用户：调用 `step/{stage}/run` 的编排与 Agent 节点、平台运维。
- 成功标准：API 重启后子进程继续完成；死 pid 自动重发、活 pid 复用；`run.json`
  不残留 running；响应返回可轮询 meta 路径。

## Scope

### In Scope
- stage 子进程改为独立进程组/会话启动（setsid/nohup 或等价 detached 方式），
  脱离 API 生命周期。
- `run.json` 增加 stage pid 与启动标识字段；`step/run` 入口据此判活。
- 异常退出时状态收敛（running → 失败终态）与产物目录落盘保障。
- `step/run` 响应返回可轮询的 `meta.json` 路径。

### Out of Scope
- 引擎/沙箱自身的进程管理（非本链路）。
- 前端进度展示与对外接口契约字段变更（如需要另行提案）。
- workflow API 整体高可用/滚动重启策略。

## Technical Approach

### 接入边界
`step/{stage}/run` 路由、`run_analysis` 子进程入口与 run 目录落盘点都在**任务编排
运行时（vod 服务）**内；本仓 `grape` 提供平台服务端与 runtime 域共享组件。因此本仓
交付共享实现 + 接入契约 + 回归，与 Issue #5217（run stage meta）、#6082（run input
artifact）同一接入边界。

### 实现路径
1. 启动点：子进程创建增加独立会话/进程组（`start_new_session=True`），stdin 指向
   `DEVNULL`、stdout/stderr 重定向到文件，避免父进程退出带走管道。
2. 状态写回：`run.json` 写入 stage `pid`、`pgid`、`started_at`、`cmdline`，旧字段保留
   以兼容；原子写（tmp + `os.replace`）。
3. 判活：`step/run` 读 `run.json`，用 `os.kill(pid,0)` 判存活，并用 `/proc/<pid>/cmdline`
   与进程组二次校验，避免 pid 复用误判；存活 → 复用并返回 running + meta 路径；已死 →
   收敛失败并自动重发一次。
4. 收敛：子进程结束/异常时先执行产物落盘钩子，再写终态，避免残留 running；落盘失败
   同样收敛为失败终态并记录原因。
5. 响应：返回可访问的 meta 路径与当前状态，供 agent 轮询。

### 关键设计决策
| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 脱离方式 | 线程池 / 独立进程组 | 独立进程组(start_new_session) | 简单可靠，契合现有子进程模型 |
| 判活数据源 | 外部锁 / DB / 文件 | run.json stage pid | 无 schema 变更，就近可读 |
| 死进程处理 | 报错给调用方 / 自动收敛重发 | 自动收敛 + 重发一次 | 减少无谓重试且不残留 running |
| 复用粒度 | 按 stage / 按 run | stage + run 标识 | 避免旧 run 进程被误复用 |

## Acceptance Criteria
- [ ] API 重启后，正在运行的 stage 子进程不被杀死并继续完成。
- [ ] 子进程异常退出时 `run.json` 状态被更新为终态（非残留 running），可从 meta/目录判断失败。
- [ ] `step/run` 对已死 pid 自动重发一次，对存活 pid 复用，不重复拉起。
- [ ] 响应包含可轮询的 meta 路径与当前状态。
- [ ] 旧 `run.json` 格式向后兼容，历史数据可读。
- [ ] 现有测试通过，新增测试覆盖上述场景。

## Risks & Mitigations
| Risk | Impact | Mitigation |
|------|--------|------------|
| 独立进程组产生孤儿进程 | Med | 结束写终态 + 僵尸按已死判活并后台回收；容器退出统一回收 |
| pid 复用误判 | Med | 记录 started_at/进程组并校验 cmdline 前缀二次确认 |
| 重发导致重复执行 | Med | 重发前加 stage 级锁/幂等标记 |
| run.json 并发写 | Low | 原子写（tmp + rename） |

## Open Questions
- 无