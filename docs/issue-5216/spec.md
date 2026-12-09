# Issue #5216 Spec — 反馈 resolved 与关联 Issue 真实 stage/status 联动

## Objective
让 user_feedback 的 `resolved` 与关联 Issue 的真实 stage/status 联动、可核对，消除「已解决」虚高。

## Scope
- `src/api/feedback_status.py`：自动推导状态支持非终态回退；保留人工终态不被覆盖。
- `src/domains/mgmt/routes/feedback.py`：读接口透出关联 Issue 实时 stage/status 与「待验证」标记；`PUT /feedback/{fid}/status` 对非终态关联 Issue 要求二次确认。
- `MyFeedbackDetail.vue` / `MyFeedback.vue`：展示关联 Issue 实时状态与「待验证」徽标，新增 i18n 词条并升 cacheVer。
- 复用既有 feedback reconcile 周期（`sync_feedback_statuses` / `sync_external_feedback_statuses`）收敛。

## Out of Scope
- 不改 Issue 流水线 stage 语义与引擎调度。
- 不新建反馈数据表结构（复用 `handler_name` 区分人工 vs 自动）。

## Acceptance Criteria
- [ ] 反馈详情可见关联 Issue 实时 stage/status（processing / failed / 未调度 events=0）。
- [ ] 关联 Issue 非终态时 resolved 显示「待验证」或经对账回退。
- [ ] 定时对账在 Issue 达成终态后收敛；异常可回退。
- [ ] `PUT /feedback/{fid}/status` 对非终态关联 Issue 有二次确认。
- [ ] admin 手工 resolved/closed 不被自动对账覆盖。
- [ ] 现有测试通过，新增测试覆盖非终态回退与 resolved 校验。