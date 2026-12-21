# Issue #4827 接入契约与消费方改动清单

## 结论：run.json 落盘与 run detail 路由都不在本仓

`grep -rn "run.json\|api/vod/runs\|engine_task_id" src/`（`weekly-mys`）无运行态落盘生产者；
`runs/<id>/`、`GET /api/vod/runs/{id}` 与引擎子进程管理都在**任务编排运行时（vod 服务）**。
本仓只提供共享组件。本 PR 交付：

1. 唯一实现 `src/domains/runtime/engine/run_engine_status.py`；
2. 本文档：退出落盘 / 失联补写 / run detail 暴露三处的接入契约；
3. `tests/runtime/test_issue_4827_run_engine_status.py`。

## 公开契约（只依赖 `__all__` 列出的符号）

```python
from src.domains.runtime.engine.run_engine_status import (
    RunEngineRecordFile, expose_engine_state, derive_engine_verdict,
    apply_engine_started, apply_engine_exit, mark_engine_lost,
    reconcile_record, sweep_lost_runs, resolve_artifacts_landed, pid_alive,
    ENGINE_RUNNING, ENGINE_FAILED, ENGINE_EXITED, ENGINE_UNKNOWN,
    FIELD_ENGINE_STATUS, FIELD_ENGINE_STARTED_AT,
    FIELD_CAN_CHAIN, FIELD_NEEDS_RERUN,
)
```

### 1. 引擎启动：写 running

```python
store = RunEngineRecordFile(f"{run_dir}/run.json")
store.mark_started(engine_task_id=<id>, engine_pid=<pid>)
```

在子进程拉起、pid 已知后调用；清空上一轮退出字段。

### 2. 引擎退出：写终态

```python
store.mark_exit(status="failed", exit_code=<code>, exit_at=<iso>,
                artifacts_landed=<bool>)
```

- 退出钩子/父侧监控都调用此入口；`status` 只能 `failed` / `exited`；
- `artifacts_landed` 由落盘完成标记给出；不传则保留记录原值；
- `exit_at` 只在观测到退出时传；失联补写不写该字段，扫描时刻不冒充退出时间；
- 若产物已落盘（如 `01_clean/out.json` 完成）、引擎其后死亡，仍写
  `engine_status=failed` 但 `artifacts_landed=True`，下游得到 `can_chain=True`。

### 2b. 无退出钩子时：从 stage meta 派生产物是否落盘

被杀 / 服务重启时引擎没有机会写 `artifacts_landed`。此时派生（不落盘）复用
`run_result_ingest` 的既有判定，**不默认 False**：

```python
from src.domains.runtime.engine.run_engine_status import (
    derive_engine_verdict, resolve_artifacts_landed,
)

# 单段：当前段 meta.status == "success" → 产物已落盘
resolve_artifacts_landed(rec, run_dir=run_dir, stage="01_clean")
# 全链：五段（或场景链阶段名）全部 success
resolve_artifacts_landed(rec, run_dir=run_dir, stages=STAGE_ORDER)

verdict = derive_engine_verdict(
    rec, process_alive=False, run_dir=run_dir, stage="01_clean")
```

- 显式 `artifacts_landed` 优先（退出钩子权威）；
- 无 `run_dir` / `stage` / `stages` 时结果为 `None`（unknown），
  `can_chain`/`needs_rerun` 均 False、reason=`artifacts_unknown`——不把「不知道」判成重跑。

### 3. 服务重启：补写失联 running

```python
counts = sweep_lost_runs(
    runs_root,
    alive_check=lambda rec: <True/False/None>,   # 用你方心跳/推进方判定
    stages=STAGE_ORDER,                          # 可选：派生 artifacts_landed
)
```

- **接入位置**：放进 vod 既有的周期巡检，与 `sweep_stuck_agent_tasks_once` /
  `sweep_ingest` 同一轮调用。`sweep_stuck_agent_tasks_once` 扫的是**
  `agent_tasks` 台账**（DB 行），不覆盖 `runs/<id>/run.json`（文件态）——两者数据源
  不同，故这里新增 run 级扫描而不改动台账扫描的语义。
- 筛选口径：`engine_status=running`，以及仅有 `run.status=running`、缺引擎字段的
  **历史记录**（引擎可能早已不在），一并纳入补写，避免旧 run 永远停留 running。
- `alive_check` 返回 `False` 才补写 `engine_status=failed`；`None` 不动（不误伤）；
- 不传 `alive_check` 时按 `engine_pid` 判活：`os.kill(pid, 0)` 并核验
  `/proc/<pid>` 启动时刻是否晚于 `engine_started_at`，重启后复用的 pid 判为死引擎；
  无 pid 的记录跳过；
- 读-判-写在**同一把文件锁**内完成，并发 `mark_started`/`mark_exit` 不被旧快照覆盖；
- 幂等：已终态记录原样保留，重复扫描不覆盖已观测退出码/时间。

> 旧记录可能只有 `engine_task_id` 无 `engine_pid`。这类记录请传 `alive_check`，
> 以任务台账/心跳/推进方判断存活，避免仅凭缺失 pid 直接判失联。

### 4. run detail 暴露

`GET /api/vod/runs/{id}` 组装响应时：

```python
run_view.update(expose_engine_state(
    run_record, process_alive=<bool|None>,
    run_dir=<run_dir>, stage=<current_stage>, stages=STAGE_ORDER))
```

输出字段：`engine_status` / `engine_task_id` / `engine_pid` / `engine_started_at` /
`exit_at` / `exit_code` / `artifacts_landed` / `can_chain` / `needs_rerun` /
`engine_reason`。传 `run_dir`/`stage`/`stages` 时 `artifacts_landed` 与派生判定按
stage meta 计算；不传则为 `unknown`。
这不是把原始 `run.json` 透传，而是经 `build_engine_fields` 归一（旧记录缺省 unknown）。

## 消费方改动清单（vod 运行时仓库）

| # | 改动点 | 改动 |
|---|--------|------|
| 1 | 引擎子进程退出钩子 / 父侧监控 | 判定失败时 `RunEngineRecordFile.mark_exit(status="failed", exit_code=..., artifacts_landed=...)` |
| 2 | 既有周期巡检（与 `sweep_stuck_agent_tasks_once` / `sweep_ingest` 同轮） | `sweep_lost_runs(runs_root, alive_check=..., stages=...)` 补写失联 running（含历史记录） |
| 3 | `GET /api/vod/runs/{id}` | 追加 `expose_engine_state(record, process_alive=..., run_dir=..., stage=..., stages=...)` |
| 4 | 控制器/sre 消费 | 以 `can_chain` / `needs_rerun` 决策，不再仅轮询 `run.status=running` |

> Spec 变更模块表中 `engine/{service,scheduler,agent,worker_report_queue}.py`、
> `routes/runs.py` 均在 **vod 运行时仓库**；本仓对应的共享实现与台账扫描是
> `run_engine_status.py` 与 `cleanup.py`。本仓不直接改 vod 文件，接入以本契约为准。

## 向后兼容

- 旧 run 记录无新字段：读时缺省 `engine_status=unknown`，`can_chain/needs_rerun` 均 False，
  不会报错、不会误判；
- 新写入只增字段，不改 `status` 等既有字段语义；
- `engine_status` 非白名单值归一为 `unknown`。

## 回归

```bash
python3 -m pytest tests/runtime/test_issue_4827_run_engine_status.py -q   # 27 passed
```

覆盖：旧记录缺省 unknown、判定表全分支、stage meta 派生产物（单段/全链）、
产物未知不误判重跑、退出写入只接受终态且不伪造退出时间、失联幂等与历史记录补写、
并发退出不被扫描覆盖、存活/未知存活不误伤、run detail 投影、扫描计数与非法目录跳过、
pid 判活与重启后 pid 复用识别。