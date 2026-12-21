# Issue #7171 需求：合入结果与 PR head 一致性（landed_sha 口径）

## 现象

PR #3870 记录 head `13082ecb`（含审查整改 F-1..F-4），但合入 daily 的提交是更早的
`438e40cf`（整改前版本）。落树快照在 head 之前生成并被复用，合入动作没有在发起时刻
重读源分支 tip。整改层合入后静默消失，只能靠 #4015 二次落树补回。

## 根因

- 合入路径把 PR 对象记录的 `head.sha` 当成落树基准，没有在发起时刻重读源分支 tip；
- 上游返回的实际落树 sha 没有对外回传，偏差不可被发现；
- 文档没有说明「PR 对象的 `head.sha` 不等于已合入内容」，下游按错误口径判断。

## 期望行为

1. 合入发起时重读源分支 tip，以该 tip 作为落树基准；PR 记录的 head 只作对账输入。
   两者不一致显式记录 `head_snapshot_stale`，按配置告警或阻断。
2. 合入后回传 `landed_sha`（实际落树/合并 sha）与 `head_sha_at_merge`，写入响应与
   合入完成事件。
3. `landed_sha` 与合入时刻 head 不一致时显式暴露：提交图可判定 landed 包含 head（或
   提交树相同）为内容一致，landed 是 head 的祖先（更旧快照）为 `mismatch` 并告警；
   树不同不单独判 `mismatch`（merge/squash/rebase 落树建立在前进的 base 上），无法判定
   为 `unverified` 且不记为通过。`GRAPE_MERGE_LANDED_SHA_MODE=block` 时发起快照失配
   或源分支 tip 不可解析直接阻断。
4. 文档注明「PR 对象的 `head.sha` 不等于已合入内容，下游须以 `landed_sha` 核对」。

## 验收

- 落树内容 == 合入时刻 head 内容（`landed_sha==head` 或提交树相同）；
- 响应恒含 `landed_sha`/`head_sha_at_merge`/`landed_sha_status`/`landed_sha_mismatch`；
- 快照早于 head（落树内容更旧）时显式 `mismatch` 并回传真实 `landed_sha`；
- 合入前源分支被重推时以发起时刻 tip 为基准，偏差显式记录；
- 回归用例覆盖上述两条路径。
