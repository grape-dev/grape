# Tasks: Issue #7088

- [x] T1 新增 `vcs/issue_create_fields.py`（归一/校验/原生映射/回读比对）
- [x] T2 GitCode provider 规则映射 `priority → issue_severity`
- [x] T3 `VcsApiClient.create_issue` 透传字段
- [x] T4 `git-repo issues create` 模型、校验、写入与回读核验
- [x] T5 统一 `issues create` 透传字段并在建单后回读核验
- [x] T6 `issues detail` 回读透出 `priority`/`issue_type`
- [x] T7 OpenAPI description / help 文档 / 静态契约更新
- [x] T8 新增字段落地、非法值、回读用例并跑通相关测试