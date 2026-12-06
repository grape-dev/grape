# Issue #6031 任务拆解

- [x] T1 纳入 #6022 唯一实现（`_pull_files_payload` / `_pull_files_fetch_all` /
      `_pull_page_total` 及其契约用例）
- [x] T2 `merge_gate._pull_files_all_pages` 委派唯一实现，删除本地翻页循环
- [x] T3 `files_enrich.fetch_files_via_api` PR 分支委派唯一实现，删除本地翻页循环
- [x] T4 三形态分页用例（GitHub / GitCode / GitLab，100+20→120）
- [x] T5 负向用例（上游无总数不把页内条数当总数；未知形态显式未知）
- [x] T6 源级收敛守卫（翻页实现仅存 git_repo_api 一处）
- [x] T7 回归：merge_gate / files_enrich / #6022 契约用例通过