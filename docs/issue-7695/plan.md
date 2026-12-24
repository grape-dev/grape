# Issue #7695 方案设计

## 隔离装配（`src/domains/runtime/agents/sandbox/_compat_module.py`）

- `build_bwrap_cmd` 增加 `force`（启动探针绕过 `GRAPE_AGENT_SANDBOX` 开关）与
  `extra_ro_paths`（补充探针解释器前缀等只读挂载，避开系统挂载重复项）。
- 保持 `--unshare-all`（含 `--unshare-pid`）后 `--proc /proc` 的挂载顺序，
  注释锚定 PID namespace 与 procfs 同源约束；装配中无 `/` 或 `/proc` bind 覆盖。

## 启动自检（`src/domains/runtime/engine/isolated_pidns.py`）

- `run_isolated_probe`：在真实 `build_bwrap_cmd` 装配内运行探针，校验自身
  `getpid()`/`/proc/self`/`/proc/<pid>/stat`，父进程读存活子进程 stat，进程锁
  排他竞争，脱离会话子进程记录 PID 后由新进程读取（重启判活）及杀后不可见。
- `startup_selfcheck`：`GRAPE_ISOLATED_PIDNS_SELFCHECK=strict|degrade|off`
  （默认 `degrade`）；失败时 `strict` 抛 `PidNsSelfCheckError` fail-fast，
  `degrade` 写 `GRAPE_ISOLATED_PIDNS_DEGRADED=1` 与 reason 并告警，`off` 跳过。
- 接入 `agent.py` 与 `cloud_worker.py` 启动入口：strict 阻断启动（exit 79），
  degrade 显式降级继续启动。

## 测试

`tests/runtime/test_issue_7695_isolated_pidns.py`：
- 装配 argv 含 PID namespace 与 `/proc` 挂载、无 procfs 覆盖、补充只读路径去重；
- 真实 bwrap 探针覆盖 PID 一致、子进程 stat、进程锁与重启判活；
- 启动自检 strict/degrade/off 与环境默认模式。
