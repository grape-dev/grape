# Plan: Issue #4827 — 引擎退出运行态收口

## 落地模块

`src/domains/runtime/engine/run_engine_status.py`，复用 `run_stage_meta` 的
`read_json` / `atomic_write_json`（原子写、同目录 tmp）/ `file_lock`（读改写串行）/
`now_iso`（时间戳），以及 `run_result_ingest.is_safe_run_id`（扫描时拒绝非法 run 目录名）、
`read_stage_status` / `chain_all_success`（无退出钩子时派生产物是否落盘）。
锁与时间戳不在本模块复制——同一份实现由 `run_stage_meta` 导出，避免两处语义漂移。

## 数据模型

run 记录（`run.json`）顶层新增：

| 字段 | 语义 |
|------|------|
| `engine_status` | running / failed / exited / unknown |
| `engine_task_id` | 引擎任务标识（审计用） |
| `engine_pid` | 引擎子进程 pid，用于判活 |
| `engine_started_at` | 引擎启动时刻，与进程实际启动时间比对，识别重启后的 pid 复用 |
| `exit_at` / `exit_code` | 引擎退出时间 / 退出码；失联补写不伪造退出时间 |
| `artifacts_landed` | 本 run 产物是否已落盘；退出钩子写入优先，缺失时从 stage meta 派生，判不出为 unknown |

派生（不落盘，读时计算）：`can_chain`、`needs_rerun`、`engine_reason`。

## 判定表

| engine_status | process_alive | artifacts_landed | can_chain | needs_rerun | reason |
|---------------|---------------|------------------|-----------|-------------|--------|
| running | False | True | True | False | artifacts_landed |
| running | False | False | False | True | engine_lost |
| running | False | unknown | False | False | artifacts_unknown |
| running | True/None | * | False | False | engine_running |
| failed/exited | * | True | True | False | artifacts_landed |
| failed/exited | * | False | False | True | artifacts_missing |
| failed/exited | * | unknown | False | False | artifacts_unknown |
| unknown | * | True | True | False | artifacts_landed |
| unknown | * | False/unknown | False | False | engine_status_unknown |

`can_chain` 始终由 `artifacts_landed` 决定，与引擎死因无关：这是 issue 的核心
（`01_clean` 已落盘、引擎其后死亡 → 应接链而非重跑）。`artifacts_landed` 判不出时
保持 unknown，两判定都为 False——不把「不知道」误当成「需重跑」。

## 写入路径

1. `apply_engine_started`：置 running、清退出字段、写 `engine_started_at`。
2. `apply_engine_exit`：只接受 failed/exited；未显式传 `artifacts_landed` 时保留记录原值；
   `exit_at` 只在观测到退出时写入，失联补写留空。
3. `mark_engine_lost`：把 running（或仅有 `run.status=running` 的旧记录）改成 failed，
   已终态原样返回（幂等，保留已观测退出码/时间）。
4. `RunEngineRecordFile`：读-改-原子写，复用 `run_stage_meta.file_lock`。不暴露裸 `write()`，
   避免绕过 `apply_engine_exit` 的终态约束。

## 失联补写

`reconcile_record(record, alive_check)`：可跟踪 running 且 `alive_check` 返回 False 才补写；
返回 None（未知）保持不动。`sweep_lost_runs(runs_root, ...)` 扫描 `runs/<id>/run.json`，
在**同一把文件锁内读-判-写**（并发 start/exit 不被旧快照覆盖），单 run 失败不阻断整轮；
传入 `stages` 或记录自带 `stage` 时先派生 `artifacts_landed` 再写失联标记。

`pid_alive(pid, started_at=...)` 除 `os.kill(pid, 0)` 外，读 `/proc/<pid>` 启动时刻：
进程启动明显晚于 `engine_started_at` 即判为复用的 pid（死引擎），不再误判存活。

## 测试

`tests/runtime/test_issue_4827_run_engine_status.py` 覆盖旧记录兼容、判定表全分支、
stage meta 派生产物、退出写入不伪造退出时间、失联幂等与历史记录补写、
并发退出不被扫描覆盖、run detail 投影、扫描计数、pid 判活与 pid 复用识别。