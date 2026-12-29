# Implementation Plan: Issue #8048 — Hermes session task env refresh

## Overview
在 Hermes 隔离 home 记录 gateway 启动时的任务环境身份（任务 id + token 指纹，不落明文 token），新任务身份变化时终止持久化 gateway 进程并清理控制文件，使新 ACP 进程按当前任务 env 重建 gateway 与 shell 快照，同时继续从 state.db 恢复 Hermes 会话历史。

worker 侧在任务起跑前校验 `GRAPE_SESSION_TOKEN` 是否属于当前任务，校验结果为未知（tokens 端口未绑定、DB 不可用等）时保留 token；确认失效时重新调用 `/api/tasks/{id}/env` 获取当前任务 env 并回写运行 env。重试次数与退避经环境变量占位（`GRAPE_SESSION_TOKEN_REFRESH_ATTEMPTS` / `GRAPE_SESSION_TOKEN_REFRESH_DELAY_SECONDS`），未配置时单次尝试、不睡眠，登记见 `docs/10-design/grape-context/pending-values.md`。

gateway 进程识别优先用 psutil 校验 cmdline 含 gateway 且 `HERMES_HOME` 匹配当前 iso_home；psutil 不可用时经 `os_adapter.proc_cmdline` / `proc_environ` 回退读取进程信息，无法确认身份时跳过终止。psutil 同步纳入四处 worker 依赖清单，`os_adapter.terminate_process_tree` 与既有 `TERM_GRACE_SECONDS` 覆盖 Linux 与 Windows；`shared_home_mode` 降级路径同样执行刷新。

## Task List
- [ ] T1 `hermes_acp.py`：任务环境身份标记、gateway 进程识别/终止、会话恢复路径刷新接线。
- [ ] T2 `agent.py`：任务 token 有效性自检与当前任务 env 重取兜底。
- [ ] T3 新增 `tests/runtime/test_issue_8048_hermes_session_task_env_refresh.py` 回归测试。
- [ ] T4 运行相关现有测试与自审查后创建 PR。