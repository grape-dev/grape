# Spec: Issue #7705 — task 单活跃引擎会话互斥与工作区/租约 session 隔离

## 目标

同一 task_id 在任意时刻至多存在一个活跃 engine 会话；redispatch 仅在上一轮会话终态后拉起新会话；workspace/branch 租约按 session 维度隔离并只能由持有者释放，杜绝两个会话共用同一 worktree/分支导致提交覆盖与文件误删。

## 范围

- 任务执行入口（worker `agent.py` / direct `direct_executor.py`）启动会话前登记会话；同 task 已有活跃会话先收敛，收敛失败拒绝启动。
- 任务终态写回关闭对应执行代次的活跃会话。
- redispatch 入口校验上一轮 engine 会话是否终态；未终态拒绝重派。
- workspace 租约文件增加 `session_id`，有效租约被其它 session/任务占用时拒绝覆盖，仅持有者（task_id + session_id）可释放；工作区在飞判定识别同任务其它 session 的 live lease。
- branch 租约 holder 增加 session 维度，同任务不同 session 互斥，释放只能由原 holder 完成。
- 并发/重派/租约归属回归测试。

## 验收标准

- [x] 同 task 存在未终态活跃会话时，新会话启动先取消旧会话；取消失败则拒绝新会话，任一时刻至多一个 active 会话；
- [x] 同 task 并发/重派场景不共用同一 worktree/分支租约，租约释放归属严格校验；
- [x] redispatch 在上一轮会话未终态时拒绝，会话终态后可重派；
- [x] 新增并发/重派/租约隔离回归测试并通过。