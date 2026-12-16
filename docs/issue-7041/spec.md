# Issue #7041 Spec：settings agent runtimes 的 name 非 canonical

> 权威 Spec 见 Issue #7041 评论 id=210664080；本文为实现侧摘要。

## 目标

`settings agent runtimes` 每条 runtime 行都能无歧义映射到 canonical 引擎：
- 行内提供 canonical `engine` 字段；
- `name` 收敛为 canonical（或 meta 声明的 alias 展开）；
- display / uid / 实例身份只留在 `display_name` / `engine_uid` / `instance_name`。

## 现状

152 行中 11 行 `name` 非 canonical 也非 alias：`AISHELL`（17706/18420）、
`repro-probe-cli` 与 `gt_rnt40_qa_engine` 探针名、以及沙箱 uid 串
（形如 `hermes:<session>:<credential>:<provider>-…`，与 instance_name 同值）。
同一 runtime 在 `events detail.engine_type` 已是 canonical，两处口径不一致。

## 期望行为

- 归一真值源唯一取 `engines meta`（canonical + aliases），接口侧不另建映射、不做前缀推断。
- 未命中 canonical/alias 时 `engine` 置空且 `name` 保留原值（fail-closed）。
- 注册写入对 `name` 引擎段归一（`aishell`/`AISHELL` → `hwcloud`），复合名保留身份尾段。
- 存量脏行读时归一兜底（不回写库；一次性回填为可选收敛项）。

## 验收

- [ ] 11 个复现 id 的 `name` 落在 canonical 集合或 alias 展开内；17706 → `hwcloud`。
- [ ] 每行 canonical `engine` 与 `events detail.engine_type` 对同一 runtime 一致。
- [ ] 沙箱 uid 串只出现在 `engine_uid` / `instance_name`，不再出现在 `name`。
- [ ] 归一不使用前缀推断；未命中时 `engine` 为空且不改写原值。
- [ ] 现有测试通过，新增夹具覆盖别名展开与 fail-closed。

## 范围外

- #6484 `--type` 按 page_type 过滤：不改筛选语义，归一不使用 page_type。
- #6537 `events detail` 字段：仅作对照口径。
- Settings 前端引擎面板改造另单跟进。
