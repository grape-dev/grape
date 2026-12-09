# Issue #5216 Task Breakdown

- [x] feedback_status：终态判定、人工识别、内部/外部非终态回退
- [x] mgmt public：同步分页查询补 `handler_name` 列
- [x] routes/feedback：读接口透出 `issue_stage/issue_status/needs_verification`；resolved 二次确认
- [x] MyFeedbackDetail.vue / MyFeedback.vue：实时状态与待验证徽标
- [x] i18n zh/en 词条 + cacheVer 升版
- [x] 新增/更新测试：非终态回退、人工保护、resolved 校验、读接口字段