# Plan — Issue #6267

## 方案

在 A2A 在途同根因复核的候选视图生成点（`src/api/a2a_dispatch_guard.py`
`_candidate_view`）补齐仓库限定信息，归并 / 关联目标单结构化字段同时带
`repo_key` / `repo`，正文 `ref` 由裸编号改为全限定 `owner/repo#number`。

## 改动

1. `_candidate_view(kind, number, title, verdict, overlap, repo_key="")`：
   - `repo_key` 经 `from_repo_key` 派生 `owner/repo`；
   - `ref` → `owner/repo#N`（PR 保留 `PR ` 前缀）；无 `repo_key` 时回退旧形态；
   - 新增 `repo_key` / `repo` 结构化字段。
2. 两处候选构造（open PR + 兄弟 Issue）传入 `repo_key`。
3. 归并 / 关联透传链路（`guard_inflight_root_cause_dispatch`、
   `run_a2a_dispatch` 的 folded 响应、`potential_related_issues`）自动继承
   全限定引用与 `repo_key`，无需二次改动。

## 测试

新增 `tests/runtime/test_issue_6267_merge_notify_repo_qualified.py`：
候选视图全限定 / 无 repo 回退 / 归并 `duplicate` 带 repo / folded 响应透传。