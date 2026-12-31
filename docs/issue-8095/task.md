# Issue #8095 — 任务拆解

- [x] 修正 `bwrap.py` git 遮蔽顺序与目录/文件节点类型，覆盖 worktree/commondir 与全局 git 配置。
- [x] 改造 `network.py` UDS 为按任务独占 `0700` 子目录并在结束时清理。
- [x] 收敛 `bwrap.py` 中 `_real_home/` 共享 RW 路径为只读。
- [x] 为 `repogit.py` 所有宿主机 git 调用注入 `core.hooksPath`/`core.fsmonitor`/`core.sshCommand` 防护。
- [x] 补充单测与真实 bwrap 集成测试并验证通过。
