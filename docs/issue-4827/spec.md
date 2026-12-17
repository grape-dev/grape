# Spec: Issue #4827 — 引擎子进程异常退出后 run 运行态如实反映引擎失联

> 目标分支：`weekly-mys`。来源：Issue #4827 正文 + 用户反馈 15217 + Issue Agent Spec。
> 同型接入单：#5217（run stage meta 同轮一致）、#6082（input artifact 登记）、#6219（链末端入库兜底）。

## 目标

引擎子进程异常退出（含被杀、服务重启）后，run 记录不再长期停留 `running`。
run 记录暴露引擎生命周期字段，并派生 `can_chain` / `needs_rerun`，使 sre 与控制器能区分
「产物已落盘、待接链」与「引擎已失联、需重跑」。

## 背景 / 现状

run 568（CodeArts，stage=clean）引擎子进程 `status.json=failed`（疑似服务重启），
发生在 `01_clean` 落盘之后；但 `run.json` 仍为 `running`，`engine_task_id` 无推进方。
控制器只按 `run.status=running` 等待终态，链因此停滞；sre 只能从产物侧人工判定。

## 接入边界（跨仓，必须诚实声明）

`run.json` 落盘、run → task_dir 映射、`GET /api/vod/runs/{id}` 路由都在**任务编排运行时
（vod 服务）**，不在本仓。本仓按 #5217 / #6082 / #6219 同型口径交付：

1. 共享实现 `src/domains/runtime/engine/run_engine_status.py`；
2. 接入契约 `docs/issue-4827/integration.md`（vod 侧退出落盘 / 失联补写 / run detail 暴露三处改动）；
3. run 级用例 `tests/runtime/test_issue_4827_run_engine_status.py`。

生产闭环（引擎死后 run.json 落地 engine_status）依赖 vod 侧按契约接线并部署，本 PR 不宣称生产已修复。

## 范围

### In

- 引擎生命周期字段：`engine_status`（running/failed/exited/unknown）、`engine_task_id`、
  `engine_pid`、`engine_started_at`、`exit_at`、`exit_code`、`artifacts_landed`。
  `engine_started_at` 供失联判定核验进程启动时刻，挡住重启后的 pid 复用。
- 派生判定：`can_chain`（产物有效待接链）、`needs_rerun`（引擎失联需重跑）与
  `engine_reason`（判定依据）。
- 产物落盘判定：`artifacts_landed` 由退出钩子写入时以其为准；被杀/重启无退出钩子时，
  按 run 目录的 stage `meta.json` 经 `run_result_ingest.read_stage_status`
  （单段）或 `chain_all_success`（全链）派生；无 run 目录则保持 `unknown`，
  **不默认 False**，避免 `01_clean` 已落盘却判成需重跑。
- 退出写终态：`apply_engine_exit` 只接受 failed/exited，非法写 running 抛错；
  `exit_at` 仅由真实退出观测写入，失联补写不把扫描时刻冒充退出时间。
- 失联识别：`reconcile_record` / `sweep_lost_runs`，以 pid 判活（含启动时刻核验）+
  可注入 `alive_check`，幂等补写、不误伤存活或未知存活的 run；
  `sweep_lost_runs` 以 `run.status=running` 兜底，补写缺 `engine_status` 字段的历史记录。
- 旧记录兼容：缺字段读时缺省 `unknown`，不报错。

### Out

- 不改 vod 侧 run 落盘流程与 run detail 路由（另一个仓库）。
- 不改造引擎内部执行算法与产物内容。
- 不做自动重跑编排策略（只提供判定依据，重跑由控制器/sre 决策）。

## Acceptance Criteria（本仓交付面）

- [x] 引擎异常退出后写入 `engine_status=failed/exited`，记录不再被本模块当作运行中。
- [x] run 记录可投影出引擎状态字段（含退出时间/退出码/产物是否已落盘）。
- [x] 产物已落盘 → `can_chain=True`；失联且产物未落盘 → `needs_rerun=True`；
      产物无法判定 → 两项均 False 且 reason=`artifacts_unknown`，不误判重跑。
- [x] 无退出钩子时 `artifacts_landed` 由 stage meta 派生（单段 success / 全链 success）。
- [x] 存活或存活性未知的 running 记录不被误标为失联；重启后 pid 复用不冒充存活；
      失联补写幂等、不覆盖并发观测到的退出码。
- [x] 仅有 `run.status=running`、缺引擎字段的历史记录被扫描补写为 `engine_status=failed`。
- [x] 旧记录缺字段时读取缺省 unknown，不报错。
- [x] 新增用例覆盖异常退出、被杀/重启、产物已落盘、产物未落盘、并发退出五类场景。
- [ ] 生产闭环「vod 侧 run detail 暴露字段」——依赖 vod 接线部署，本仓范围外。

## 风险与缓解

| Risk | Impact | Mitigation |
|------|--------|------------|
| 误判产物有效性导致错误接链/重跑 | High | `can_chain`/`needs_rerun` 只由 `artifacts_landed` 判定；缺失时从 stage meta 派生，判不出保持 unknown，进程失联不直接等于产物无效 |
| 误伤在跑的 run | High | pid 判活 + 启动时刻核验，`alive=None` 时不改；vod 可注入基于心跳的 `alive_check` |
| run.json 并发写覆盖 | Med | 复用 `run_stage_meta.file_lock`（进程内 path 锁 + best-effort `fcntl`），扫描在锁内读-判-写；同目录 tmp `os.replace` 原子写 |
| 旧记录兼容 | Low | 读时缺省 unknown，失联补写幂等 |