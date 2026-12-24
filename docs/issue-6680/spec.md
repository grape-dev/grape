# Issue #6680 — beta compose 拓扑应用日志无采集路径

> 需求文档（Coding Agent 依据 Issue Agent 已发布 Spec 编写，评论 id 209400000）。

## 现象

beta（ecs-grape-master-005-0001/-0002，compose 五容器拓扑）的 mgmt/event/worker/insight
应用日志在 Loki 30 天零条；同环境 nginx 网关流正常（`service_name=nginx-gateway,
job=grape-beta, env=beta`）。prod 四进程链路正常（`env=prod, service_name=grape-mgmt` 等有流）。

## 根因（Issue Agent 已核实）

- `deploy/docker-compose.yml` 五容器统一 `logging.driver: json-file`，compose 栈内无 alloy/promtail，
  容器日志没有任何采集路径。
- `deploy/alloy-config.alloy` 是宿主机四进程版：只采 `/tmp/grape-{mgmt,event,worker,insight}.log`
  与 `/var/log/nginx/{access,error,scanner}.log`，对 compose 容器不生效。
- `deploy/alerts.yml` / `deploy/grafana/alerts/` 无「某 (env, service_name) 日志不再上送」断流告警，
  导致静默 30 天无人发现。

## 需求（In Scope）

1. `deploy/docker-compose.yml` 新增 alloy 采集服务：docker socket + `/var/lib/docker/containers:ro`
   只读挂载，随栈启动。
2. 新增 `deploy/alloy-config.compose.alloy`：`discovery.docker` + `discovery.relabel` + `loki.source.docker`
   直读五容器 json-file 日志，打 `service_name`（grape-mgmt/grape-event/grape-worker/grape-insight/nginx-gateway）
   与 `env` 标签；宿主机版 `deploy/alloy-config.alloy` 保持等价不动。
3. 断流告警：按 `(env, service_name)` 的「连续 N 分钟无新增行」，覆盖 beta 与 prod，
   落地与 `deploy/grafana/alerts/` 现有供给一致（`import-dashboards.sh` 幂等导入）。
4. `deploy/README.md` 补「各拓扑日志采集链路与 Loki 自检」一节，含 curl 查询 Loki 的验收命令。

## Out of Scope

- 不改应用日志格式与业务代码；不重构 prod 现有采集链路。
- 查询侧问题（#6505 全域断流、#6600 时间窗偏移）不在本条范围。

## 验收

- beta `{env="beta", service_name=~"grape-(mgmt|event|worker|insight)"}` 在 Loki 持续有流，
  按 README 命令可复现。
- 断流告警：停采某 `(env, service_name)` 后 N 分钟内触发，恢复后自动恢复。
- 四进程拓扑不受影响：`/tmp/grape-*.log` 采集与 `nginx_upstream_502_total` 派生链路不变。
- 配置/告警文件语法校验通过（本仓以 tests/deploy 断言承载）。
