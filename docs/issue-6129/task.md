# Issue #6129 任务拆解

- [x] 定位收口入口与 WARNING 来源（`service.py` `_finalize_org_aggregate_on_complete` /
  `_auto_advance_after_complete`）。
- [x] 新增聚合归属/重排判定 helper 与事件 payload 读取。
- [x] 收口入口区分 `not_org_aggregate` / `aggregate_dispatch_ref_missing` / 正常路径。
- [x] 调用侧 `not_org_aggregate` 走 `pending_review`，缺失 dispatch 保留 stage。
- [x] 新增单测覆盖普通/聚合缺失/聚合正常三条路径。
- [x] 运行相关测试、`make lint`、`scripts/check-arch.py`。
- [ ] 创建 PR 并通知 QA。