# Issue #4833 接入契约与消费方改动清单

## 结论：启动点、`step/{stage}/run` 与 run 目录都不在本仓

本仓（`grape`）是平台服务端 API 与 runtime 域实现；`run_analysis` 子进程入口、
`step/{stage}/run` 路由与 `runs/<id>/<stage>/` 落盘都在**任务编排运行时（vod 服务）**内。
本分支可复现核对：

```bash
grep -rn "run_analysis\|step/{stage}\|vod-task-\|/api/vod" src/   # 无生产者
```

因此本 PR 的交付物是**唯一共享实现 + 接入契约 + run/stage 级回归**，由 vod 服务在
启动点、`step/run` 入口与子进程退出钩子中复用；不在本仓新增 `step/...` 路由。

> **跨仓交付声明（不夸大本 PR 效力）**：本 PR 交付共享组件 + 接入契约 + 本仓回归，
> **不等于修复 #4833 生产缺陷**。vod 侧的「启动点改用独立进程组 / step/run 判活复用
> 与单次重发 / 退出先落盘后终态 / 响应透出 meta 路径」四处接入属另一个仓库，由
> Issue #4833 继续跟踪；vod 侧接入 PR 合入并部署、按下方「vod 侧验收」取证后，才可
> 宣称生产已修复。本 PR 的合并说明与 Issue 评论均按此口径。

## 公开契约（只依赖 `__all__` 列出的符号）

```python
from src.domains.runtime.engine.run_stage_process import (
    STATUS_RUNNING, STATUS_SUCCESS, STATUS_FAILED,
    ACTION_TERMINAL, ACTION_REUSE, ACTION_DISPATCH, ACTION_FAIL,
    stage_paths, read_stage_state,
    spawn_detached, SpawnedProcess,
    record_process_start, plan_stage_dispatch, dispatch_stage_process,
    finish_stage_process, converge_dead_process, poll_payload,
    inspect_stage_process, verify_process_identity, is_pid_alive,
    StageProcessFile, StagePathNotAllowed, StageProcessSpawnError,
)
```

### 路径：`stage_paths(run_dir, stage)`

```python
paths = stage_paths(task_dir, "A_classify")
# {"stage_dir": ".../A_classify",
#  "state_path": ".../A_classify/run.json",
#  "meta_path": ".../A_classify/meta.json"}
```

`stage` 只允许安全名字（无 `/`、`\`、`..`），越界抛 `StagePathNotAllowed`。

### 启动：`spawn_detached(argv, *, cwd=None, stdout_path=None, stderr_path=None, env=None, cmdline_marker="")`

返回 `SpawnedProcess(pid, pgid, cmdline_marker, process)`。

- 固定 `start_new_session=True`：子进程进入独立会话/进程组，API 重启不会连带杀死；
- `stdin=DEVNULL`，`stdout/stderr` 写文件（父进程不保留管道，退出不影响子进程）；
- `cmdline_marker` 用于 `/proc/<pid>/cmdline` 二次校验；缺省取 `argv[0]` 的 basename。

### 状态写回：`record_process_start(state_path, *, pid, pgid=None, cmdline_marker="", redispatch=False, now=None, extra=None)`

| 写入 | 值 |
|------|----|
| `status` / `state` | `running` |
| `pid` / `pgid` | 本轮 stage 子进程与独立进程组 |
| `started_at` | 本轮启动时间 |
| `cmdline` | 判活校验前缀 |
| `redispatch_count` | `redispatch=True` 时 +1，否则归零 |
| `exit_code` / `finished_at` / `error` | 清除上一轮残留 |

保留 `run.json` 其余旧字段，原子写（tmp + `os.replace`）。

### 判定：`plan_stage_dispatch(state, *, max_redispatch=1)`

返回 `{action, redispatch, phase, pid, pgid, status, terminal, ...}`：

| `action` | 条件 | 调用方行为 |
|----------|------|------------|
| `terminal` | `status` 为 `success`/`failed` | 直接返回终态与 meta，不拉起 |
| `reuse` | 进程存活且进程组/cmdline 校验通过 | 返回 running + meta，等待现有进程 |
| `dispatch` | 无进程、进程已死或 pid 已被复用；且重发额度未用尽 | 拉起一次并记录 |
| `fail` | 曾有进程且已死，`redispatch_count >= max_redispatch` | 收敛为失败终态，不再拉起 |

`phase` 区分 `alive` / `stale`（pid 存活但身份不符）/ `dead` / `legacy`（旧 run.json
无 pid）/ `terminal`。僵尸进程（`Z`/`X`）按已死处理；刚拉起时 cmdline 可能暂空，按
不可核验处理并保留进程组口径，不据此判 stale。

### 派发编排：`dispatch_stage_process(state_path, spawn, *, max_redispatch=1, now=None)`

在 stage 级锁内完成「判定 → `spawn()` → 记录」，并发 `step/run` 最多拉起一次：

```python
result = dispatch_stage_process(
    state_path,
    lambda: spawn_detached(
        [sys.executable, run_analysis_path, run_id],
        cwd=task_dir, stdout_path=stdout_path, stderr_path=stderr_path),
    max_redispatch=1,
)
# result: {"action", "spawned", "state", "decision", ...}
```

`spawn` 可返回 `SpawnedProcess`、`subprocess.Popen` 或含 `pid/pgid/cmdline_marker`
的映射。`action=fail` 时结果 `state` 已是失败终态。

### 收敛：`finish_stage_process(state_path, *, status=None, exit_code=None, output_hash=None, flush=None, error="", now=None, extra=None)`

- 先调用 `flush()`（写产物 / 落 meta），**再**写终态；`flush` 抛错同样写失败终态并记录
  `error`，绝不残留 running；
- `status` 缺省按 `exit_code` 推导（0 → success，其余 → failed）；显式非终态抛 `ValueError`；
- `pid`/`pgid` 保留，便于事后判定。

### 重启清理：`converge_dead_process(state_path, *, flush=None, now=None, error="")`

API 重启后的 orphan 清理入口调用它，避免无人再次 `step/run` 时 run.json 永久残留
running：

- 子进程仍存活 → 不收敛（`reason=alive`）；
- 已写终态 → 不动（`reason=terminal`）；
- 无 pid 且从未启动 → 不动（`reason=not_started`）；
- 已死 / pid 被复用 / 旧 `status=running` 无 pid → 先 `flush` 再写失败终态
  （`converged=true`）；`flush` 抛错同样写失败终态并记 `error`。

### 轮询载荷：`poll_payload(state_path, *, meta_path=None)`

```json
{
  "status": "running", "state": "running", "terminal": false,
  "pid": 3679746, "pgid": 3679746, "alive": true, "identity_ok": true,
  "phase": "alive", "state_path": "/.../A_classify/run.json",
  "meta_path": "/.../A_classify/meta.json"
}
```

`meta_path` 为绝对路径，供 agent 直接访问产物。

### 文件级门面：`StageProcessFile(state_path, meta_path=None)`

`read / record_start / inspect / plan / finish / dispatch / payload` 为上述函数的薄封装，
`meta_path` 缺省取同目录 `meta.json`。

## 消费方改动清单（vod 运行时仓库）

| # | 改动点（按职责定位） | 改动 |
|---|----------------------|------|
| 1 | stage 启动点（原 `subprocess.Popen(...)`） | 改用 `spawn_detached(...)`：独立会话、I/O 落文件、记录 `pid/pgid/cmdline_marker`。 |
| 2 | `POST step/{stage}/run` | 入口先用 `dispatch_stage_process(state_path, spawn_fn)`：`reuse` 直接返回 running，`dispatch` 只拉起一次，`fail` 返回失败终态；不再无脑重开。 |
| 3 | `run_analysis` 退出钩子 | 用 `try/finally` + 信号处理调用 `finish_stage_process(..., flush=write_artifacts)`：先落盘再写终态；`flush` 失败也写 failed。 |
| 3b | API 重启后的 orphan 清理 | 原「无活体进程直接标 failed」改为 `converge_dead_process(...)`：先落盘钩子再收敛失败终态；存活进程保留，不误杀。 |
| 4 | `step/run` 响应 | 透出 `poll_payload` 的 `status` 与 `meta_path`（及可选 `pid/phase`），供 agent 轮询，减少以 `meta.json` 缺失判失败的无谓重试。 |
| 5 | 旧 run.json | 直接用 `read_stage_state` / `inspect_stage_process`：无 `pid` 的历史行按 `legacy` 处理，`status=running` 且无 pid 视为已死，自动重发一次；不要求迁移。 |

### 启动点接线示意（vod 侧照抄可执行）

```python
from src.domains.runtime.engine.run_stage_process import (
    dispatch_stage_process, spawn_detached, poll_payload, stage_paths)

paths = stage_paths(task_dir, stage)

def _spawn():
    return spawn_detached(
        [sys.executable, RUN_ANALYSIS, run_id],
        cwd=task_dir,
        stdout_path=os.path.join(paths["stage_dir"], "stdout.log"),
        stderr_path=os.path.join(paths["stage_dir"], "stderr.log"),
    )

result = dispatch_stage_process(paths["state_path"], _spawn, max_redispatch=1)
payload = poll_payload(paths["state_path"], meta_path=paths["meta_path"])
return {"action": result["action"], **payload}
```

### 退出钩子接线示意

```python
from src.domains.runtime.engine.run_stage_process import finish_stage_process

def _write_artifacts():
    atomic_write_json(meta_path, result_meta)   # 产物先落盘

try:
    code = main()
    finish_stage_process(state_path, exit_code=code, flush=_write_artifacts)
except Exception as exc:
    finish_stage_process(
        state_path, status="failed", exit_code=1,
        error=str(exc), flush=_write_artifacts)
```

> 不要先写终态再补产物；也不要仅在正常返回路径写终态，否则 SIGTERM/异常仍会残留
> running（Spec 风险项「异常收敛」）。

## 向后兼容

- 旧 `run.json` 无 `pid/pgid/cmdline/redispatch_count`：`read_stage_state` 原样可读，
  `inspect` 归为 `legacy`；`status=running` 且无 pid 视为已死，重发一次；无 status 的全新
  目录按首次派发处理，不算重发；
- 新增字段均为增量，`status`/`state` 语义不变；`redispatch_count` 缺省 0；
- 原子读写、stage 级文件锁与时间/状态口径统一复用 `run_stage_meta` 的
  `read_json` / `atomic_write_json` / `file_lock` / `now_iso` / `norm_status`，与 #5217 的
  meta 写入同一把锁、同一口径，读侧不会看到半写文件。

## 本仓回归

```bash
python3 -m pytest tests/runtime/test_issue_4833_run_stage_process.py -q
python3 -m pytest tests/runtime/test_issue_5217_run_stage_meta.py -q
python3 scripts/check-arch.py
make lint
```

覆盖：父进程退出后子进程继续完成、活/死/僵尸判活与回收/pid 复用判定、fork/exec 窗口 cmdline 暂空
不误判 stale、复用不重复拉起、死进程单次重发、额度用尽收敛失败、并发 `dispatch` 只拉起
一次、先落盘后终态、落盘失败仍写终态、重启清理收敛（活/死/终态/旧格式）、meta 路径载荷、
旧 run.json 兼容。

## vod 侧验收（跨仓，由 Issue #4833 跟踪）

1. 启动一条 `step/{stage}/run`，确认 `run.json` 含 `pid/pgid/started_at/cmdline`；
2. 重启 workflow API，确认子进程仍在（`/proc/<pid>` 存活）并最终落盘产物；
3. 再次调用 `step/run`：存活期间返回 `action=reuse`/`status=running` 与 meta 路径，
   不产生第二个子进程；杀掉子进程后调用一次 → `action=dispatch` 且仅重发一次，
   再次调用 → `action=fail`，`run.json` 为失败终态；
4. 子进程异常退出：`run.json` 收敛为 failed（非 running），`error`/`exit_code` 可读；
   `meta.json` 路径可访问；
5. 旧 run（无 pid）读取不报错，按 legacy 重发一次并收敛。