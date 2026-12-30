# Issue #8095 — 方案设计

1. `bwrap.py`：调整 `_add_git_shields()` 调用顺序到 `--bind <codebase>` 与 `--bind <cwd>` 之后；新增 `_shield_path()` 按目标是目录/文件选择只读空目录或 `/dev/null`；解析 `.git`/`worktree`/`commondir` 并遮蔽 hooks/config；对 `~/.gitconfig` 与 `$XDG_CONFIG_HOME/git/config` 追加遮蔽。
2. `network.py`：`NetworkProxy.start()` 创建 `~/.grape-sandbox-uds/<task-dir>/proxy.sock`，权限 `0700`；`stop()` 删除 socket 并清理任务目录。
3. `bwrap.py`：`rw_paths` 中位于宿主机 `_real_home/` 下的目录/文件统一放入只读挂载列表，不再以 `--bind` 共享可写挂载；任务级 `GRAPE_TASK_RW_DIRS` 保持按任务映射。
4. `repogit.py`：新增 `_git_command()` 统一生成 `git -c core.hooksPath=/dev/null -c core.fsmonitor=false -c core.sshCommand=false ...`，替换所有宿主机 git 调用并在 `_run_git` 中设置 `GIT_SSH_COMMAND=/bin/false`。
5. 测试：新增 `tests/runtime/test_issue_8095_sandbox_isolation.py` 覆盖参数顺序、节点类型、worktree commondir、真实 bwrap 遮蔽、并发 UDS 隔离与全局 git 配置绕过。
