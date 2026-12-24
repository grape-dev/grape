# Issue #7596 — 任务拆解

1. [x] `repo_key.py` 增加 owner 保留词判据与新错误码。
2. [x] `git_repo_api.py` 渲染新错误码。
3. [x] `repo_archive_watch.py` 结构门控 + 去重 debug。
4. [x] 回归测试：`test_issue_4087_repo_identity.py`、`test_issue_6045_repo_archive_watch.py`。
5. [x] 运行 pytest 相关用例并核对结果。