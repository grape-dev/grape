# Issue #6718 Plan：孪生外关编号映射校验

## 改动点
1. `src/domains/runtime/vcs/api_client.py`
   - `remember_ref_404(..., ttl=None)`：允许调用方显式指定负缓存 TTL（缺省仍走 60s 环境钳制）。
   - 新增 `REF_404_PERMANENT_TTL = 86400`（24h）：孪生编号探针的 404 不会自愈，永久缺失不重探。
   - `get_issue(..., quiet_404=False, neg_cache_ttl=None)`：404 可静默（不落 `negative-cached` WARN）并按指定 TTL 落盘；默认行为不变。
2. `src/domains/runtime/routes/issues.py`
   - `_try_close_issue_for_repo(..., require_mirrored_number=False)`：孪生侧先做存在性校验——`get_issue(quiet_404=True, neg_cache_ttl=REF_404_PERMANENT_TTL)`；
     - 上游 404 → `skipped`（不发 close_issue）；
     - 上游存在 → 用返回的 state 做幂等判断后关闭（省一次 get_issue_state 往返）；
     - 鉴权失败 → `auth_error`，沿用既有 token 刷新 / bot 兜底；
     - 其它不可判定 → `skipped` + WARN，不盲关。
   - `_close_vcs_issues()`：仅对镜像循环传 `require_mirrored_number=True`；`message` 只按主平台结果派生；补一条 close 汇总 INFO（primary / skipped / failed 分桶）供巡检。
3. 测试：新增 `tests/runtime/test_issue_6718_mirror_close_number_mapping.py`，覆盖缺失跳过、存在关闭、24h 负缓存与静默、message 平台归因。

## 关键决策
| 决策 | 选择 | 理由 |
|------|------|------|
| 24h 负缓存作用域 | 只用于孪生外关探针 | 通用读路径需在编号新建/授权恢复后快速重探；孪生编号空间差异是永久事实 |
| 不可判定时是否仍关闭 | 不关闭（skipped） | 盲关必产生无效上游；编号映射未确认时关闭没有正确性收益 |
| 鉴权失败处理 | 返回 `auth_error` 走既有回退链 | 保留用户 token 失效后刷新 / bot 兜底语义 |
| message 归因 | 只看主平台 | 主平台成功即调用方视角成功，孪生编号空间差异不是用户错误 |

## 测试 seam
`_close_vcs_issues()` 全链（patch `src.api.issues_center._mirror_repo_keys` + `human_token.write_tokens` + `VcsApiClient._request`），断言结果字典、上游调用序列、负缓存 TTL 与日志；`_try_close_issue_for_repo` 的 message 归因用 `_try_close_issue_for_repo` 结果打桩。

## 提交拆分（TDD 红/绿）
1. `test(#6718): 孪生外关编号映射校验先写失败测试`（红）。
2. `fix(#6718): 孪生外关先校验编号映射 + 24h 负缓存 + message 平台归因`（绿）。