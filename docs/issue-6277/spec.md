# Spec: Issue #6277 — 托管列表页仓库元数据随 GitCode rename 刷新

> Target branch: arch-weekly-11-yaw｜接入类：否

## 目标

GitCode 侧仓库改名后，托管版控制台「仓库托管列表页」至少在下一次进入时展示最新仓库名，
无需改 webhook / OAuth / 白名单，也不影响 Agent 流水线与既有推送。

## 现状与根因

`managed_repos` 的 `repo_key` / `full_name` 停留在改名前的值；列表接口
`list_managed_repos` 的 `full_name` 直接由旧 `repo_key` 派生，因此改名后仍展示旧名。

## 方案

读路径兜底刷新：进入托管列表页时，按仓库当前地址复用 `VcsApiClient` 拉取 GitCode
最新仓库信息；命中改名则回写 `managed_repos.repo_name/full_name`，列表读取刷新后的
存储字段。刷新按仓库维度 TTL 缓存，控制上游调用频率。

- 主键关联：本地记录以 `repo_key` 关联更新，不改写 `repo_key` 主键（避免列表查询触发迁移）。
- 失败回退：上游查询/回写失败保留本地旧值，列表仍可用（fail-open）。
- 展示口径：`get_managed_repos` 优先返回存储的 `full_name`，缺失时回退旧派生逻辑。

## 验收

- [x] GitCode 改名后进入列表页展示新名
- [x] 列表刷新按 TTL 控制频率，失败回退旧值
- [x] Agent 流水线 / webhook 链路不改动，无回归
- [x] 现有测试通过；新增用例覆盖改名刷新与失败回退