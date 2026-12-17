# Task — Issue #6771

1. [x] `a2a_sha_authority.normalize_pr_ref()` + `build_sha_authority_payload` 归一。
2. [x] `a2a_dispatch.apply_a2a_sha_authority` 归一 `pr_number`。
3. [x] `POST /api/a2a/base-sha/resolve` 接受 `pr_number=0`、新增 `task_id` 锚点与
   `spec_ready` / `environment_ready`。
4. [x] 测试 `tests/runtime/test_issue_6771_no_pr_dispatch.py`。
5. [x] 自审查 + PR + A2A QA。