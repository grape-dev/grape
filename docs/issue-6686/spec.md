# Spec — Issue #6686：/tmp 高水位告警的生产加载闭环（兜底 + 规则集自检）

来源：Issue #6686 spec（issue agent 评论 id=209418626，可开发性评级 ready）。本文件是仓库内的需求基线，冲突时以 Issue 评论为准。

## 目标

生产对 worker `/tmp`（tmpfs，占用即钉住物理内存）高水位形成可见告警闭环：
规则在生产实际加载、被查询到、在 >85% 主机上带 `host` 标签 firing，不再等派发侧
水位门把引擎拉黑才以「调度熔断」暴露。

## 基线事实（dev-liufei @ 9a8bd569，已复核）

- `deploy/alerts.yml` 已含 `GrapeWorkerTmpUsageWarning/Critical`（0.8/0.9 两档）与
  `GrapeHostTmpUsage*` —— **不得重复合入、不得改阈值**。
- `deploy/grafana/alerts/alerts-grape-sre.json` 仅 3 条规则，无 /tmp 规则；生产
  Grafana 36 条规则里 tmp 相关为空。
- `alerts.yml` 需人工在 `prometheus.yml` 加 `rule_files` + SIGHUP 才被生产加载
  （当前未加载）；`import-dashboards.sh --check` 只按 `(folder,title)` 报存在/缺失，
  无 alertname 集合 diff，也无「告警规则自身缺失」的元规则。

## In Scope

1. **兜底规则落 provisioning**：`alerts-grape-sre.json` 新增 `GrapeWorkerTmpUsageHigh`
   （`grape_node_tmp_used_ratio > 0.85`，for 10m，severity warning，annotation 保留
   `{{ $labels.host }}` 与 /tmp 处置说明）；README 规则表补行，并改写「只放未覆盖规则」
   约定为「允许一条带退出条件的兜底：`alerts.yml` 进入生产 rule_files 加载路径后删除」。
2. **规则集自检**：新增 `deploy/grafana/alerts/expected-alertnames.txt`（必载 alertname
   清单）；扩展 `import-dashboards.sh --check`：Prometheus `/api/v1/rules` ∪ Grafana
   `/api/v1/provisioning/alert-rules` 的 alertname 集合与清单求差，缺失逐条打印并以
   非 0 退出；同时产出元告警 `GrapeAlertRuleSetIncomplete` 落 provisioning。
3. **文档**：`deploy/README.md` 补「生产启用 `alerts.yml` 的 rule_files + SIGHUP +
   `promtool check rules`」一段，并说明自检的调用方式。

## Out of Scope

- 不改 `alerts.yml` 阈值（0.8/0.9），不动清运逻辑（#4445），不新增告警服务。
- 不做 provisioning 与 `alerts.yml` 的**全量** diff（生产有意只加载一部分，全量 diff
  会长期误报；以 manifest 限定必载集合）。

## 验收标准（节选自 spec）

- 生产 `GET /api/v1/provisioning/alert-rules` 出现 /tmp 规则，表达式与 annotation 带
  `host` 标签；
- 0.967/0.905/0.902 三台 worker 有 firing（或已清理到 <85% 并附 `df -h /tmp` 记录）；
- 心跳 `last_seen_at` 超过 `GRAPE_NODE_TMP_STALE_SECONDS` 的失联 worker 不再 firing；
- 人为让 manifest 指向的某条 alertname 两侧都不存在时，`--check` 非 0 退出并逐条
  打印缺失项，且对应元告警可见；
- 现有校验脚本与测试通过，`promtool check rules deploy/alerts.yml` 通过。
