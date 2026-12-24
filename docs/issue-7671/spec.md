# Spec: Issue #7671 — repos project info 引擎不可用结构化原因与降级语义

## 目标

`repos project info` 在 codegraph 引擎不可用时返回可机读、可行动的结构化原因，
`degraded` 与基线实际质量一致，`engine_version` 只承载真实版本，不再写入原始异常文本。

## 范围

- `meta.engine_version`：探测失败不写异常文本，引擎可用时刷新覆盖历史污染值。
- `meta.engine_error_code` / `meta.engine_error_hint`：区分 `engine_missing`、
  `engine_index_missing`、`engine_probe_failed` 并给出安装/索引/探测指引。
- 无索引判定补充新版 CLI 文案，使「引擎在但无索引」时 `degraded=true`。
- 读取侧统一归一：`load_project_info` 与 `load_project_info_with_obs` 共用 helper，
  为缺少新字段的旧基线派生结构化原因并净化被异常文本污染的 `engine_version`。
- 回归测试覆盖：无引擎 / 有引擎无索引 / 有引擎有索引 / 探测失败 / 旧基线归一 / 双入口一致。

## 不在范围

- codegraph 构建期预置对安装链的多入口一致性调整。
- 降级兜底填充算法（同族 #7590）。
- 技能包降级探索逻辑。

## 验收标准

- [ ] 无 codegraph：`degraded=true`、`engine_error_code=engine_missing`、
      `engine_error_hint` 含安装指引，输出不含 `Errno 2` 异常文本。
- [ ] 引擎可用但仓库无索引：`degraded=true`、`engine_error_code=engine_index_missing`，
      `engine_version` 为真实版本。
- [ ] 引擎可用且有索引：`degraded=false`，`engine_version` 为真实版本（历史污染值被覆盖）。
- [ ] 三分支回归测试通过，两读取入口语义一致；现有相关测试通过。