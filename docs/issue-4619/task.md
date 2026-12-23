# Task: Issue #4619

- [x] WIP 快照函数（stash create + 未跟踪文件 + 任务级 ref/记录 + base 校验）
- [x] 干净工作区/非 issue worktree/仓库或 agent 不匹配/扫描或 stash 失败 的 no-op 与 fail-closed 语义
- [x] 普通引擎超时自动重试边界接入（`_will_retry=True`；cloud 路径不适用）
- [x] 同机接管/requeue 终止前接入 WIP 快照
- [x] 重试启动恢复提示注入（一次性，写入失败不重复注入）
- [x] 恢复命令可用与任务成功收尾清理 WIP ref/归档
- [x] 陈旧 WIP 归档 cleanup 回收
- [x] 回归测试：超时接线端到端；快照→重置丢失→恢复一致；干净 no-op；
      非 issue/mismatch 跳过；两个失败路径 fail-closed；提示仅一次
- [x] 既有 tests/runtime/test_task_timeout_retry.py 通过
