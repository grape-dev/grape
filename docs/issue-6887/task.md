# Issue #6887 任务拆解（task）

- [x] T1 读 Issue 正文与已发布 Spec，定位 `os_adapter` 清理原语、`executor` 收尾路径、`cleanup` 巡检挂载点
- [x] T2 `os_adapter`：`/proc` 归属原语（进程快照 / 逃逸反查 / 存活与存活时长 / 祖先链）
- [x] T3 `os_adapter`：`terminate_process_tree` 两级清理（SIGTERM → 宽限 → SIGKILL，事实回传）
- [x] T4 `executor`：`_terminate_proc` / `terminate_task_agents` 统一两级清理并记录 killed/escaped/failed/escalated
- [x] T5 `cleanup`：进程级 orphan 巡检查询 + 回收闸门 + 计数
- [x] T6 新增 `tests/runtime/test_issue_6887_proc_cleanup.py`（setsid 孙进程 / SIGTERM 超时升级 / 巡检计数）
- [x] T7 跑相关测试与既有进程终止套件回归
- [x] T8 自审查（5 轴 + pre-PR 增量黑名单 / 敏感扫描 / commit message 全英文）
- [x] T9 提交、推送 `feat/issue-6887`、建 PR（base=dev-zj）、Issue 评论告知、A2A 通知 QA

## 复审整改（PR #3848 QA 第 1~2 轮）

- [x] T10 归属判据收敛为 `dir_within` 单一实现，剥 cwd 的 `" (deleted)"` 后缀（三处前缀比较合一）
- [x] T11 信号计数以送达为准：`killed` 只收成功送达，失败进 `failed`；升级 SIGKILL 前复核 `starttime`（pid 复用护栏）
- [x] T12 命令行标记改 token 边界匹配，短词不再裸子串命中
- [x] T13 数值 env 容错解析（`_env_float` / `_env_int`），两个默认值如实标注「暂定 + 所需测量」
- [x] T14 收尾宽限统一取 `PROCESS_TERM_GRACE_SECONDS`（取消 / 流作用域保留 3s 并注明理由）
- [x] T15 活跃态集合派生 kernel `ACTIVE_TASK_STATUSES`（含 `pending_self_report`），两处查询共用
- [x] T16 巡检移出副本锁（`sweep_loop` 锁释放后单独调），加单轮回收上限，进程计数不并入 `cleaned`
- [x] T17 指标通路：`proc_orphan_metrics_snapshot` → 心跳 → 迁移 `202612160006` → `grape_node_proc_orphan_*{host}`
- [x] T18 新增两套指标回归（心跳写侧 / 控制面采样），三套测试登记 `.github/workflows/lint.yml`
- [x] T19 文档对账：spec / plan 与实现一致（宽限共用、指标通路、锁位置、暂定值来源）

## 复审整改（PR #3848 QA 第 3 轮增量）

- [x] T20 归属判据零残留：`find_process_by_cwd`（os_adapter）与 `_kill_stale_engine`（agent）改走 `proc_cwd` + `dir_within`，删除 readlink + `startswith` 前缀比较
- [x] T21 逃逸反查作用域收敛到候选自身 cwd：巡检不再把节点 `WORKSPACE_DIR` 当终止 root，避免波及其它任务工作区（含活跃任务）
- [x] T22 巡检计数对账：信号失败只记 `failed`，不再同时计入 `kept`
- [x] T23 `grape_node_proc_orphan_*` 阈值规则入 `deploy/alerts.yml`（failed / escalated / removed 撞单轮上限）；迁移号对账为 `202612160006`
