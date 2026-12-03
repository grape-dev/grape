# Plan: Issue #5378

## 实现路径

1. `issues.py` 新增 `_pipeline_readout(repo_keys, number, events, seq_domain)`：
   - 分别组装 live（`_pipeline_from_events`）与 archive（`_pipeline_from_archive`）段；
   - `auto` 默认两域并存时合并（archive 历史在前、live 当前在后），只存在一域时用单域；
   - `live` / `archive` 显式选单域；`merged` 强制合并；
   - 顶层输出 `seq_source` / `seq_sources` / `as_of` / `latest_seq` /
     `live_latest_seq` / `archive_latest_seq`；
   - 调用 `attach_seq_domain_mismatch` 输出域不一致信号。
2. detail 与 `/{owner}/{repo}/{number}/pipeline` 端点改用该助手，新增可选 query
   `seq_domain`；VCS 兜底出口同口径。
3. detail 顶层用 `_attach_detail_readout` 叠加 live 读数域/时点与 pipeline mismatch。
4. `pipeline_status.attach_seq_domain_mismatch`：读数域（`seq_sources`）不含 live 而
   live 仍有事件 → `seq_domain_mismatch=true`，reason 枚举
   `archive_read_domain_excludes_live_events` / `read_domain_excludes_live_events`
   （中性命名：仅判「域是否含 live」，不比较两域序号时序）。
5. 文档与测试同步。

## 兼容性

- 只增字段，不改既有 `segments` 结构；既有 `seq_source` 段级语义不变。
- 唯一行为变更：live+archive 并存时由 archive 短路改为合并，符合本 Issue 目标。