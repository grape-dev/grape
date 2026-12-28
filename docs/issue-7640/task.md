# Issue #7640 任务拆解

- [x] status 聚合纳入 dispatch 在途记录（Issue 维度 + event 维度回退）
- [x] 在途条目透出 `seq` / 目标 agent / 状态 / 创建时间 / `observed_head_sha`
- [x] 409 冲突响应附带既有执行的 `observed_head_sha`
- [x] head 取值收敛为 `observed_head_sha_from_payload`，qa_gate 复用
- [x] 契约与接口文档补字段
- [x] 用例覆盖 409↔status 同 seq 命中（a2a 与非 a2a 在途）