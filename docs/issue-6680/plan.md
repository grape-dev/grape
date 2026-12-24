# Issue #6680 — 方案设计

## 总体

按 Spec 的「单一采集器、配置按拓扑拆两份、断流告警走现有 Grafana 供给」路线：

| 件 | 决策 | 理由 |
|---|---|---|
| 采集器 | alloy 容器随 compose 栈启动 | 仓库已用 alloy，不引入第二套栈 |
| 读法 | `discovery.docker` + `loki.source.docker` 经 docker socket 直读 | 五容器已统一 json-file，改动面最小 |
| 配置组织 | 拆两份（宿主机版保持等价 / compose 版新增） | 单份配置无法同时覆盖两种路径 |
| 告警落地 | `deploy/grafana/alerts/` JSON + `import-dashboards.sh` 幂等导入 | 与现有供给完全一致，复用通知渠道 |

## compose 采集链（新增）

```
docker socket ──> discovery.docker（按容器名发现）
             ──> discovery.relabel（容器名→service_name 映射 + keep 过滤 + env/job 标签注入）
             ──> loki.source.docker（逐容器 tail）
             ──> loki.write → GRAPE_LOKI_URL（默认 beta 可达的 LGTM Loki）
```

- 容器名 → `service_name`：grape-server→grape-mgmt、grape-event-server→grape-event、
  grape-worker-server→grape-worker、grape-insight-server→grape-insight、grape-nginx→nginx-gateway。
- `env`/`job` 由 compose 环境变量注入（`GRAPE_ENV`，默认 beta；`GRAPE_JOB`，默认 grape-beta），
  与现网 nginx 流的标签口径（`job=grape-beta, env=beta`）对齐。
- keep 规则只保留五容器：未映射容器的 `service_name` 为空，被 `keep` 正则丢弃。
- 只读挂载：docker socket `:ro` + `/var/lib/docker/containers:ro`（规范要求，且便于日后切
  文件直读方案）。

## 断流告警（新增 Grafana 统一告警）

- 文件：`deploy/grafana/alerts/alerts-grape-logstream.json`（规则组 `grape-sre`，Loki 数据源）。
- 表达式：8 个 `absent_over_time({env=…, service_name=…}[10m])` 按 `or` 并集——
  每个子句对应一个固定组合（beta/prod × mgmt/event/worker/insight）。
  流正常 → 查询无序列 → `noDataState=OK`（健康）；某组合断流 → 该子句返回 1 → `$A > 0` 触发，
  告警实例自带 `(env, service_name)` 标签，天然区分「无流」与「无数据」。
- 为什么不用 `count_over_time == 0`：Loki 的区间聚合对窗口内无数据的流不产生样本，
  `==0` 永远等不到断流的那一行；`absent_over_time` 才能显式产出断流信号。
- `for: 2m` 抑制瞬时抖动；窗口 10m 即「连续 10 分钟无新增行」口径。
- `execErrState=Alerting`：查询失败（含 Loki 不可达）不允许静默成 OK。

## README 补充

新增「日志采集链路与 Loki 自检（Issue #6680）」：单机/compose、四进程、cluster 三类拓扑的
采集链路表 + curl 查询 Loki 的自检命令（`/loki/api/v1/query` 与 `query_range`）+ 断流告警
触发/恢复的操作步骤。

## 测试 seam

配置文件的公开行为即「文件内容约束」，与 `tests/deploy/test_issue_*_alerts_yml.py` 同 seam：
断言 compose 服务定义、alloy 组件与标签映射、告警 JSON 组合覆盖与 noDataState 语义、
README 验收命令在场；四进程版关键链路（/tmp/grape-*.log、nginx_502 派生）做非回归断言。
