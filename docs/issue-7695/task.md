# Issue #7695 任务拆解

- [x] 隔离装配扩展 `build_bwrap_cmd`：`force` / `extra_ro_paths`，锚定 PID/proc 同源
- [x] 新增 `isolated_pidns.py`：隔离探针（PID/proc、子进程 stat、进程锁、重启判活）
- [x] 新增启动自检：strict fail-fast / degrade 显式降级标记 / off
- [x] `agent.py`、`cloud_worker.py` 启动入口接入自检
- [x] 新增 `tests/runtime/test_issue_7695_isolated_pidns.py` 并回归既有 bwrap/阶段进程用例
