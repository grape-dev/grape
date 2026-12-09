# Task: Issue #2741

> Sensitive info: this doc contains no real IP, domain, password, account or token (all `<xxx>` placeholders)

- [x] T1 `event_store` 幂等撞键按 status 分流 + superseded 迁移：`REPLAYABLE_EVENT_STATUSES` / `is_replayable_status` / `next_replay_idempotency_key` / `mark_event_superseded` / `find_event_by_seq`；真实唯一键冲突在 `IntegrityError` 外层回退路径按 status 派生新键重试
- [x] T2 `POST /api/a2a` 幂等命中终态默认重派：同键命中 failed/cancelled/superseded 且无 force/queue → 派生 `-fr-<seq>` 新键落库，旧事件 superseded 留痕
- [x] T3 `force=true` 重派补 superseded 留痕（命中终态旧事件按新轮次键落库）
- [x] T4 `queue=true` 命中终态键入队重派：以旧终态事件为阻塞前序入队，不返回旧 failed 事件
- [x] T5 `GET /api/a2a/status` 输出 `replayable` / `suggested_idempotency_key` / `reason`，沿 `superseded_by_seq` 重派链回溯最新尝试
- [x] T6 契约与 help/docs 同步：`contracts/a2a_handoff*.schema.json`、`help/api/12-a2a.md`、`docs/openapi/12-a2a.md`
- [x] T7 单测覆盖 failed/cancelled/force/queue/status + completed/running 回归；补 `append_event` 直接同键命中 failed 的重试用例与空回退分支回归
- [x] T8 按合入分支 weekly-mys 重新基线实现 → 自审查 + 开源前置增量检查 → commit → push → PR（base=weekly-mys）
- [x] T9 PR 评论告知 + A2A 通知 QA 审查
- [x] T10 QA 两轴审查整改：删除 docs 重复分句；`task.md` 状态同步；webhook 复用 event_store 可重派常量；撞键分流下沉到 `IntegrityError` 外层回退路径并补直接落库用例