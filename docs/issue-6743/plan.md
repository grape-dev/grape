# Issue #6743 方案设计（plan）

## 落点

| 需求 | 落点 |
| --- | --- |
| 证据落盘 | 新模块 `src/domains/runtime/engine/engine_exit_evidence.py`：`write_engine_exit_artifact` 原子写 `<GRAPE_WORKER_CONFIG_DIR or ~/.grape>/engine_exit/<backend>-<ts>.json`（对齐 `_persist_env_visibility` 的落盘口径） |
| 打点拆分 | 同模块 `classify_engine_exit`（-9/-15=killed，其它非零=crash）+ `src/domains/insight/observability/__init__.py` 新 Counter `grape_engine_exit_total{kind,backend,agent_type,stderr_empty}` + 日志签名 `engine_exit_killed:` / `engine_exit_crash:`（grape obs logs 可按文本检索） |
| 空 stderr 告警 + 连续升级 | `record_engine_exit`：crash 且 stderr 空 → `engine_exit_no_stderr:` WARNING（保留 session id）；同仓连续 crash（按 (repo, backend) 分桶，exit=0 重置）≥ `GRAPE_ENGINE_EXIT_STREAK_ALERT`（默认 2）→ log.error |
| 启动健康检查 | 同模块 `engine_startup_health_check`：`<binary> --version`（默认 5s 超时），进程内每 binary 一次；fail → ERROR + executor 提前 yield done；成功缓存版本供 artifacts 使用 |

## executor 接线（`src/domains/runtime/agents/executor.py`）

1. `agent_cmd = find_cli(...)` 之后插一次性健康检查（fail-fast，异常自吞不阻断）。
2. `_run_once_impl` 的 stdout 循环里维护第二个尾采缓冲 `_exit_tail`（200 行，对齐需求口径；
   原 `_log_tail` 50 行/4KB 只服务 errors 文案，不动）。
3. done 收口前（yield ("done", ...) 之前）统一调 `record_engine_exit(_exit_code, ...)`：
   exit=0 也调用（负责重置同仓连续计数），内部自判是否产出。

## ACP 分派与主动终止

ACP 引擎走协议层，引擎的原始 stdout/stderr 管道不经过 worker。artifacts 的 stderr 依次取
`done.stderr` → `process_results[*].stderr_tail` → `done.errors`，stdout 尾取 `process_results`
的工具输出尾（无则 `done.text`）；都取不到时由 `capture_basis` 注明
`acp_protocol_no_raw_*`，也不触发 `engine_exit_no_stderr`——那条告警只属于引擎自身空遗言崩溃。

executor 主动终止的两条路径（静默超时、stdout EOF 后等待超时）按进程实际 `returncode` 归因
（-15/-9 → killed），worker 自己的终止不计入 crash 桶。

## 测试 seam

- 模块函数纯可测（classify / artifact 写盘 / streak 升级 / 健康检查缓存），用 tmp_path 与
  monkeypatch subprocess；
- executor 集成：fake 引擎脚本（复用 tests/runtime 既有 fake-subprocess 模式）跑 exit=1 空
  stderr，断言 artifacts 落盘 + 告警行 + 分类正确。

## 风险与降级

- 全部路径 best-effort（try/except 降 debug），观测不得拖垮任务（对齐 `_record_contract_missing`）；
- 健康检查只在「确定失败」（rc!=0 / 超时 / 无法执行）时 fail-fast，探不到版本（rc=0 但无输出）
  记 ok/unknown，不误杀正常引擎；
- worker 无 prometheus_client 时 Counter 为 no-op 桩（observability 既有可选导入），日志签名
  仍产出。
