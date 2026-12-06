# Issue #6100 任务拆解

- [x] T1 clone_endpoint/clone_identity：basic_password 用户名仅由令牌派生
- [x] T2 repogit：单次派生、认证错误分层、fail-closed（不回退卡值）
- [x] T3 executor/takeover/sandbox_context/repos 换券消费面同步
- [x] T4 保存期一致性校验（平台卡 + 托管仓库凭据）
- [x] T5 credential_errors 新错误码/文案/HTTP 映射
- [x] T6 测试更新 + #6100 专项用例（三种归属、错误分层、不回显令牌）
- [x] T7 运行 pytest / make lint / check-arch
- [x] T8 提交、推送、建 PR、通知 QA