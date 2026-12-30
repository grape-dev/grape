# Issue #8095 — BwrapSandbox 隔离失效与共享 UDS/HOME 风险修复

## 目标
修复 Worker 沙箱 BwrapSandbox 的三处隔离失效，恢复对不可信代码仓的隔离边界。

## 范围
- `bwrap.py`：`_add_git_shields()` 移至 `_codebase`/`cwd` 的 `--bind` 之后；文件节点用 `--ro-bind /dev/null`，目录节点用只读空目录；覆盖 worktree/commondir 与全局 git 配置。
- `network.py`：UDS 按任务独占 `0700` 子目录，`bwrap.py` 仅挂载本任务子目录，任务结束清理。
- `bwrap.py`：`rw_paths` 中宿主机 `_real_home/` 共享路径收敛为只读，覆盖 `~/.gitconfig`、`~/.config/git/config`。
- `repogit.py`：宿主机侧所有 git 调用注入 `core.hooksPath=/dev/null`、`core.fsmonitor=false`、`core.sshCommand=false`。

## 验收
- 单测断言 git 遮蔽参数序列位于 `cwd`/`codebase` `--bind` 之后，目录节点不使用 `/dev/null`。
- 真实 bwrap 集成测试：沙箱内无法修改 `.git/{config,hooks}` 与 `.gitmodules`，宿主文件不变。
- 并发任务 UDS 位于不同 `0700` 子目录，沙箱 A 无法访问/列举沙箱 B 的 socket，任务结束清理目录。
- 全局 git 配置中的 `core.hooksPath`/`core.fsmonitor` 不触发宿主机 `repogit.py` 的 git 调用。
- 共享 `_real_home/` `rw_paths` 不再以共享可写方式挂入沙箱。
