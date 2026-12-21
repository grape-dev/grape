# Task: Issue #4819

- [x] 读 Issue/Spec/评论，确认聚合跟踪单与既有实现覆盖矩阵
- [x] 定位剩余缺陷：仓库身份三元组「各自有值但互相矛盾」未被校验/纠正
- [x] `repo_key.enforce_repo_identity_env` 一致性收敛入口
- [x] `executor._fill_repo_identity_env` 收敛 + 结构化告警 + 快照标记
- [x] `event_pipeline._validate_dispatch_env_contract` 派发阶段校验 + 调用点
- [x] 回归测试 `tests/runtime/test_issue_4819_repo_identity_consistency.py`
- [ ] 自审查（5 轴 + 开源前置增量检查）
- [ ] 建 PR（base=weekly-mys）并评论告知
- [ ] A2A 通知 QA 审查