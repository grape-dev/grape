# Spec: Issue #7665 — 待澄清提问静默丢失

## 目标
- 用户没有 IM 推送目标时，awaiting_input 的待澄清通知不再静默丢弃。
- 无目标与发送失败（入队期失败、outbox 终态失败/过期）均产生结构化降级事实
  （Issue 号、用户、原因），等待卡显式标识「通知未送达」。
- 有 IM 目标的用户链路行为保持不变。

## 范围
- In：`src/domains/runtime/im/notify.py` 的三态出口；`src/domains/runtime/issues_center.py`
  的 `maybe_notify_review_point_status` awaiting 分支接入降级；`src/domains/runtime/im/outbox.py`
  终态失败/过期分支落降级；`src/domains/insight/observability/notify_degraded.py`
  记录、指标与按 Issue 聚合/限频。
- Out：不新增 IM 渠道；不改退出 awaiting_input 的唤醒路由（#7658）；不含长期停等巡检（#7270）。

## 验收
- 无 IM 目标 + awaiting_input：落一条可查降级事件，含 issue_number/user_id/reason=no_im_target，
  等待卡时间线标题显式「通知未送达」。
- 发送失败同样落降级事件（reason=send_failed），覆盖入队期无绑定与 outbox 重试耗尽/过期。
- 有目标成功入队不落降级记录，原有卡片与 outbox 行为不变。
- 同一 Issue/原因/kind 在聚合窗口内复用已有事件，不重复累积。
- 新增无目标/发送失败/正常三态测试，现有通知测试全绿。
