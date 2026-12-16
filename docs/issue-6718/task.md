# Issue #6718 Task 拆解

- [ ] 1. 红测试：`tests/runtime/test_issue_6718_mirror_close_number_mapping.py`（缺失跳过 / 存在关闭 / 24h 静默负缓存 / message 平台归因）。
- [ ] 2. 绿实现：`_try_close_issue_for_repo` 孪生编号存在性校验 + `_close_vcs_issues` message 归因与分桶日志。
- [ ] 3. 绿实现：`VcsApiClient.get_issue` 静默 404 探针 + 可指定负缓存 TTL（24h 永久缺失）。
- [ ] 4. 回归：新增用例 + `test_issue_209_close_vcs` / `test_s97_close_chain_multi_platform` / `test_issue_4343_prefix_select_404_negcache` / `test_d107_human_write_token`。
- [ ] 5. 自审查（5 轴 + pre-pr 增量检查）+ Step 5b 竞争复核 + PR。