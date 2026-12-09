# Task Breakdown: Issue #6009

- [x] 新增错误三分类模块与专属提示/结构化日志。
- [x] transient_retry 附加 category（不破坏既有 error_class/重试语义）。
- [x] fail_task / direct_executor 失败摘要与日志接入三分类。
- [x] Chat 本机直连瞬时失败同 session 退避重试（额度不重试）。
- [x] Chat SSE 透传类别字段，前端按类别渲染；中英文文案。
- [x] 新增测试：分类/提示/日志/transient 类别/SSE 字段。
- [x] `python3 scripts/check-arch.py`、`make lint`、运行时回归测试。
