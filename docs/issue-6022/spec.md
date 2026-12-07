# Issue #6022 Spec：`pulls get` 变更统计回填 + `pulls files` 输出形态唯一化

## 目标

`pulls get` 在上游不返回变更统计时，由 `pulls files` 汇总回填
`changed_files / additions / deletions`；`pulls files` 输出形态在全平台唯一化。

## 上游事实（实测，2026-12-06，grape-dev/grape + PAT）

| 端点 | 实测形态 | 分页是否生效 | 统计字段 |
|------|----------|--------------|----------|
| GitCode v5 `GET /pulls/{n}` | 平铺对象 | — | **无** `changed_files/additions/deletions` 键 |
| GitCode v5 `GET /pulls/{n}/files` | **顶层数组**（无 `_pagination`） | **否**：`page=1/2/3`、`per_page=30/100` 都返回同一份 205 条（1,378,797 字节，PR #2474） | 每文件 `additions/deletions/patch{diff}` 齐全 |
| GitHub | 顶层数组 | 是 | 每文件齐全 |
| GitLab v4 `/merge_requests/{iid}/changes`（由 `rewrite_path` 从 `/pulls/{n}/files` 改写） | `{changes:[...], overflow?}` | 否（单次全量） | 每文件 `diff`（**顶层**）、`new_path/old_path`、`new_file/deleted_file/renamed_file` |

结论性约束（代码必须以这三条为准，别照抄「GitCode 包装对象」这类二手描述）：

1. **没有任何上游返回 `_pagination`**：仓内 `grep -rn _pagination src/` 在基线树上为 0，
   GitCode/GitHub/GitLab 实测均不返回。因此「上游总数」只可能来自 provider 归一钩子
   （当前仅 GitLab 单次全量可推出条数），其余平台总数只能由「第 1 页条数 != per_page」推出。
2. **GitCode 忽略分页参数**：翻页循环必须在「本页无新增」或「条数 != per_page」时收尾，
   否则对 205 文件 PR 会翻满 20 页 × 每次 1.38MB ≈ 27MB，并把统计打成 null。
3. **GitLab 的 diff 在顶层 `.diff`**：非路由消费方（merge gate 冲突扫描、files_enrich）
   读的是 `.patch.diff`，所以取数出口必须完成 `.diff → .patch.diff` 归一，否则闸门恒空。

## 输出契约

`GET /api/git-repo/{owner}/{repo}/pulls/{n}/files` 恒返回：

```json
{"files": [ ... ], "_pagination": {"page": 1, "per_page": 100, "changed_files": 205}}
```

- `_pagination.changed_files` 只在**确知**时给值：provider 总数，或第 1 页条数 != per_page；
  恰好满页 / `page>1` / 形态未知 / 上游自报截断 → `null`（永不拿页内条数冒充总数）。
- 文件条目统一 `.patch.diff`（顶层 `.diff` 与字符串 `.patch` 均在取数/路由两处同一归一）。

`GET /api/git-repo/{owner}/{repo}/pulls/{n}`：

- 上游给了 int 统计 → 原样保留，**零额外调用**；
- 缺失 → 翻页汇总回填；拉取失败 / 无法确知 → 三字段显式 `null`（不阻断 get 主流程）；
- `changed_files` 与 `pulls files._pagination.changed_files` 在后者非 null 时相等。

## 验收

- [x] 真实 205 文件 GitCode PR：1 次上游调用，`changed_files=205 / +19233 / -1045`
      （实测值取自同一响应逐文件求和）。
- [x] 20 文件 PR：1 次调用，`20 / +685 / -210`。
- [x] 200 条满页且上游无总数：不冒充总数（`null`）。
- [x] 拉取异常：get 仍 200，三字段 `null`。
- [x] 上游自带统计：不触发 files 调用。