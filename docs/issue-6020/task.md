# Issue #6020 Task

- [x] 新增自动收口领域模块（开关/资格/幂等/留痕）
- [x] 事件接入：`issue_closed` 经单一 helper 入口（`_maybe_autoclose_issue_closed`）接入自动收口并保留原 `close_issue_tasks`；历史事件重放（`replay=True`）跳过
- [x] 仓库级/场景级开关读取与设置 API
- [x] 单测：开关默认关闭、仓库级优先、在跑节点跳过、代码产物跳过、幂等、留痕、事件键变化、接入点守卫
- [x] 既有事件过滤 / 人工闸测试回归
- [x] `check-arch.py` 通过