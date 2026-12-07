# Issue #6031 方案设计

## 单一实现落位
- `src/api/git_repo_api.py` 已是 #6022 唯一实现：
  - `_pull_files_payload`：三形态识别（GitHub 顶层数组 / GitCode `{files}` /
    GitLab `{changes}`），未知形态显式未知；
  - `_pull_files_fetch_all`：分页、去重、`hint`（权威总数）与 `complete` 判定；
  - `_pull_page_total`：总数推导单一入口，禁止页内条数冒充总数。

## 消费方收敛
1. `src/api/merge_gate.py::_pull_files_all_pages`
   - 删除本模块 `for page in range(...)` 翻页循环与 `_MAX_FILES_PAGES`；
   - 直接返回 `_pull_files_fetch_all(...)[0]`。合并门禁只消费文件列表，
     fail-open 语义由 `run_merge_gate` 现有 try/except 保持。
2. `src/domains/runtime/vcs/files_enrich.py::fetch_files_via_api`
   - PR 分支删除本模块 `for page in range(...)` 与 `_MAX_PAGES`；
   - 返回 `_pull_files_fetch_all(...)[0]`；push 事件的 compare/commit 兜底保持不动。

## 测试
- 新增 `tests/runtime/test_issue_6031_pull_files_converge.py`：
  - 三形态 × 两个消费方，100+20→120 全量断言；
  - 无总数（首页满页）→ `hint is None`；
  - 未知形态 → 空列表 + `hint None` + `complete False`；
  - 源级守卫：两个消费方均出现 `_pull_files_fetch_all` 且无翻页循环；
    全仓 `/pulls/{n}/files` 翻页循环仅 `api/git_repo_api.py`。
- 复用 `tests/mgmt/test_issue_6022_pull_stats_contract.py` 的三形态 / 总数口径用例。

## 关键决策
| 决策 | 选择 | 理由 |
|------|------|------|
| 依赖提供方式 | cherry-pick #6022 提交 | 目标基线 weekly-mys；避免合入整条 feat/issue-6022 的无关插件改动 |
| 收敛方式 | 直接委派，不抽新模块 | 唯一实现已在 git_repo_api，不再新增一层 |
| 无总数口径 | 仅短页才确定，满页/后续页为 None | 防 100 条页被误当总数 |