# Issue #7871 — 任务拆解

- [x] 需求确认与实现落点核对（Spec v2）
- [x] `fetch_repos_with_role` 组织仓补拉、并集去重、上限与异常降级
- [x] 回归既有 `fetch_repos_with_role` 用例请求断言
- [x] 新增并集/降级/权限边界/上限用例
- [x] 运行 `tests/mgmt` 相关同步与仓库列表用例
- [x] 自审查
- [x] 创建 PR、Issue 评论告知、A2A 通知 QA
- [x] QA 复审整改：`total` 交叉校验与截断 warning、上限配置化与阶段 deadline、短页/超时回归用例