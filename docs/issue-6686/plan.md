# Plan — Issue #6686

## 设计决策（承接 spec 的三项取舍）

| 决策 | 选择 | 理由 |
|---|---|---|
| 兜底规则落位 | provisioning 兜底 + 生产 rule_files 根治并行 | `rule_files` 改动不在仓库可控范围；兜底保证立即可见，根治落地后按登记的退出条件删除 |
| 自检比对范围 | manifest 必载清单（非全量 diff） | 全量 diff 因生产有意少加载而常报；manifest 才对应「缺失即报」 |
| 自检失败表达 | 退出码 + 元告警两者 | 巡检无人盯 CI 退出码；元告警保证触达 |
| Grafana 规则 title | 新规则 title = alertname（`GrapeWorkerTmpUsageHigh` / `GrapeAlertRuleSetIncomplete`） | Grafana 侧 alertname 即规则 title；title 不等于清单名则自检永远匹配不上。存量 3 条中文 title 不受影响 |
| /tmp 兜底表达式 | `max by (host)(grape_node_tmp_used_ratio) > 0.85` | 实测同指标 240 条 series / 15 台（每 host 多条），不按 host 聚合会一机多报；`max by (host)` 是本仓 `GrapeRuntimeDiskPressure*` 同款去重方式 |
| 元告警实现 | 查 `prometheus_rule_group_rules{rule_group=~"grape-(business\|gateway)"}`（Prometheus 自身 /metrics 暴露的每规则组规则数）求和，和为 0 即 firing | PromQL 无法枚举 alertname；规则组是否被加载可由该自监控指标判定。`--check`（两侧 alertname 精确 diff）与元告警（Prometheus 侧加载路径连续守卫）分工互补 |
| TTL 语义 | 兜底规则直接查询 `grape_node_tmp_used_ratio` | 该序列本身按 `GRAPE_NODE_TMP_STALE_SECONDS` 停止导出失联主机（#4445），失联读数不会钉住告警 |

## 改动清单

| 文件 | 动作 | 内容 |
|---|---|---|
| `deploy/grafana/alerts/alerts-grape-sre.json` | 修改 | 新增 `GrapeWorkerTmpUsageHigh`（85%、10m、warning、host 标签、处置说明、退出条件）与 `GrapeAlertRuleSetIncomplete`（元告警） |
| `deploy/grafana/alerts/expected-alertnames.txt` | 新增 | 必载 alertname 清单（5 条）+ 维护口径注释 |
| `deploy/grafana/import-dashboards.sh` | 修改 | `--check` 增加 §5：两侧 alertname 并集 × manifest 求差，缺失逐条打印、fail-closed、非 0 退出；新增 `PROM_URL` 变量 |
| `deploy/grafana/README.md` | 修改 | 规则表补两行；「只放未覆盖规则」约定改写为带退出条件的兜底例外；补 manifest 自检说明 |
| `deploy/README.md` | 修改 | 补「生产启用 alerts.yml（rule_files + SIGHUP + promtool）」与自检调用方式 |
| `tests/deploy/test_issue_6686_tmp_alert_provisioning.py` | 新增 | 见 task.md |

## 测试 seam

公开边界 = `import-dashboards.sh --check` 的「输入（manifest + 两个 HTTP API）→ 输出（退出码 + 缺失清单）」。
用桩 Grafana + 桩 Prometheus HTTP 服务驱动脚本真实执行（本仓 3847 契约测试同款做法），
断言：全集 → 0 退出；两侧均缺一条 → 非 0 退出且逐条打印。
另加文件级契约：manifest 每个名字必须能在 `alerts.yml`（alert:）或 provisioning title 中找到出处，
防止清单指向不存在的名字而永远红。
