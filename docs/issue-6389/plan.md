# Plan: Issue #6389

## 修改点

| 文件 | 改动 |
|------|------|
| `src/domains/runtime/engine/a2a_sha_authority.py` | `reconcile_context_sha` 不再改写正文；`extract_reference_sha` 取消「第一个 sha 样 token」兜底 |
| `src/api/a2a_dispatch.py` | 派发日志/docstring 改为「context 原样透传」，仍写入 `delivery_sha` 等字段与任务 env |
| `tests/runtime/test_issue_6389_a2a_context_verbatim.py` | 新增回归：裸 40-hex 评论 id、基准 sha 与评论 id 并存均原样回读 |
| `tests/runtime/test_issue_5108_a2a_context_delivery_sha.py` | 断言改为 context 原样、交付 sha 走结构化字段 |
| `tests/runtime/test_a2a_gate_metrics.py` | 改写分支的 metric outcome 由 `rewritten` 改为 `preserved` |

## 数据流

1. `apply_a2a_sha_authority` 取 `payload.context`（不改写）与 PR 号；
2. `build_sha_authority_payload` 解析 `pulls.get` head 为 `delivery_sha`；
3. `reconcile_context_sha` 只报告 `context` 里显式声明的基准 sha，返回正文原样；
4. 事件 payload 落库原样 `context` + 结构化 `delivery_sha` / `context_sha`；
5. `delivery_sha` 写入 `_env_extra["GRAPE_REVIEW_HEAD_SHA"]` 等同源 env。

## 边界

- 评论 id 与提交 sha 都是 40-hex，无法仅凭形态区分；因此不对正文做任何 sha 替换。
- `context_sha_original` 仅在基准 sha 与交付 sha 不一致时记录，供审计对比。
- PR 查询失败降级路径保持：保留 context 并写权威标注。

## 测试

`tests/runtime/test_issue_6389_a2a_context_verbatim.py`：

- 裸 40-hex 评论 id 的 context 经 `apply_a2a_sha_authority` 后，events 回读逐字一致；
- 基准 sha 与评论 id 并存、交付 head 已前进时，正文两者都不被改写，交付 sha 只在字段中。