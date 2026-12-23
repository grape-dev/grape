# Spec: Issue #7425 — repos project info 的 files 出参契约与降级语义

## 目标
为 `GET /api/repos/{owner}/{repo}/project-info`（CLI：`grape repos project info`）补齐稳定出参契约：
- `files` 显式声明为 `map<string,string>`（path → content 字典，权威形态）；
- 新增列表等价入口 `files_index`（有序数组，元素含 `path`/`bytes`/`available`/`reason_code`）；
- 降级态返回机器可读的 `meta.degraded_reason{code,detail,stage}` 与可执行替代取数 `meta.fallback[{source,command}]`；
- `meta.engine_version` 只承载版本字符串，异常文本迁入 `degraded_reason.detail`；
- `N/A` 章节保留字面一个契约周期，并新增可程序化判定的 `available` 标志。

## 现状
- `files` 实测为 JSON object（`.metadata.json` / `project-capabilities.md` / `project-graph.md`），消费方按列表解析即 `AttributeError`；
- `meta.engine_version` 值为 `[Errno 2] No such file or directory: 'codegraph'`（异常文本占用版本字段）；
- `project-capabilities.md` 各章节全为字面 `N/A`，无结构化可用性判定；
- `meta` 仅 `degraded:true` + 自由文本 `note`，无降级原因枚举与替代取数指引。

## 验收
- [ ] 响应 schema 声明 `files: map<string,string>`、`files_index: array`；
- [ ] `--help` 与接口文档写明两种形态与降级取数指引；
- [ ] 降级态：`meta.degraded=true`、`meta.degraded_reason.code` 非空、`meta.fallback` ≥1 条含可执行 command；
- [ ] `meta.engine_version` 不含 `[Errno`/Traceback 文本；
- [ ] 正常态：`degraded=false`、`degraded_reason` 为空、`fallback` 为空数组；
- [ ] 同一响应用「字典按 path 取」与「files_index 遍历」两种方式解析均不抛异常；
- [ ] 兼容回归：`files`/`meta`/`repo_key` 未删除，`files` 仍为字典，`meta.note` 仍存在；
- [ ] 全量相关 pytest 通过。