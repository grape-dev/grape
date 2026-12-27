# Grafana 看板（可恢复）

LGTM 容器**没有挂卷**，容器一重建，Grafana 里的数据源和看板就全没了。
所以看板 JSON 必须留在仓库里 —— 这里就是它的家。

## 恢复（容器重建后一条命令）

```bash
# 默认 127.0.0.1:3000, admin:admin
bash deploy/grafana/import-dashboards.sh

# 指向兄弟机
GRAFANA_URL=http://<sibling-host>:3000 bash deploy/grafana/import-dashboards.sh

# 只查现状，不写（Loki ruler 必载自检同批执行：Loki 不可达会非 0，见下「必载 alertname 自检」）
GRAFANA_URL=http://<sibling-host>:3000 LOKI_URL=http://<loki-host>:3100 \
  bash deploy/grafana/import-dashboards.sh --check
```

脚本做三件事，都是幂等的：

1. 探 `GRAFANA_URL/api/health`（连不上直接 fail，不假装成功）
2. 补数据源：`prometheus` / `loki` / `tempo`（按固定 uid，已存在的跳过 —— 不覆盖你手改的连接参数）
3. 用 `overwrite=true` 导入 `dashboards/*.json`（以仓库为准）

脚本只自动补**无认证**的数据源（prometheus / loki / tempo）。
`grape-mysql` 带库口令，故意不写进脚本 —— 重建后手动建一次（或从 `/etc/grape/` 下取）。
看板里如果用了它，重建时会提示数据源不存在，那时再补。

## 访问口径与网络前置

Grafana 有两条访问路径，通过 `GRAFANA_URL` 选择：

| 路径 | GRAFANA_URL | 网络前置 | 鉴权 |
|---|---|---|---|
| 兄弟机直连 | `http://<sibling-host>:3000` | 执行方与 Grafana 同在 `172.16.0.0/12` 可达网段 | `GRAFANA_AUTH=<user>:<pass>` 或 Grafana 凭据 |
| master 反代入口 | `https://<master-host>/grafana/` | 能访问业务网关即可，不依赖兄弟机网段 | 网关 `auth_basic` + Grafana 自身鉴权 |

master 反代入口位于四份 `deploy/nginx-grape-*.conf` 的 `/grafana/` location：
upstream 指向 `<grafana-host>:3000`（按实际主机名替换），`/grafana/api/health` 免鉴权仅用于探活，其余路径由
`auth_basic` 校验 `/etc/nginx/grafana-proxy.htpasswd`，并把 `Authorization` 透传给 Grafana。
上线前在 master 创建 htpasswd（内容与 Grafana Basic 凭据一致）：

```bash
sudo htpasswd -bc /etc/nginx/grafana-proxy.htpasswd <grafana-user> '<grafana-password>'
sudo chmod 640 /etc/nginx/grafana-proxy.htpasswd
sudo nginx -t && sudo nginx -s reload
```

若 Grafana 同时提供界面访问，需在 Grafana 侧配置 `root_url = https://<master-host>/grafana/`
与 `serve_from_sub_path = true`；仅 API 巡检可只配 `GRAFANA_URL`/`GRAFANA_AUTH`。
若改用来源白名单替代或叠加鉴权，允许网段应与 `deploy/fail2ban/jail.d/grape-gateway.local`
的 `ignoreip` 口径对齐（`127.0.0.1/8`、`::1`、`192.168.0.0/16`、`10.0.0.0/8`、`172.16.0.0/12`）。

## 巡检探活与降级告警

定时巡检在查询 Grafana 数据源前必须先探活，避免不可达时静默降级为 `grape obs logs` 后仍按正常收尾：

```bash
GRAFANA_URL=https://<master-host>/grafana/ GRAFANA_AUTH=<user>:<pass> \
GRAFANA_HEALTH_TIMEOUT=30 bash deploy/grafana/probe.sh
```

- 成功：`grafana_ok url=... elapsed=...s http=200 database=ok`，退出码 0。
- 失败：输出 `grafana_unreachable url=... elapsed=...s timeout=...s http=... database=... degraded=true`
  并以非 0 退出。巡检任务必须把本轮标记为 `degraded`、保留该告警行，禁止当作正常巡检结果收尾；
  降级走 `grape obs logs` 时也要同时输出不可达告警，不得静默切换。
- `import-dashboards.sh` 的可达性检查复用同一探活脚本（超时固定 8s），不可达时同样输出上述告警并退出非 0。

## 现有看板

| 文件 | uid | 说明 |
|---|---|---|
| `dashboards/grape-gsb-bus.json` | `grape-gsb-bus` | GSB 服务总线调用总览：走总线的调用速率/占比、流向、延迟、状态、实例分布，以及 HTTP 接口侧对照 |
| `dashboards/grape-task-pipeline.json` | `grape-task-pipeline` | 任务流水线：入队/派发/终态漏斗、队列深度（按来源）、排队与运行时长分位、卡死任务、Runtime 在线。回答「任务卡在哪一段」 |
| `dashboards/grape-entry-slo.json` | `grape-entry-slo` | 入口与 SLO：QPS、真实 5xx/4xx 比例、p95、错误预算（99.5%/7d）、未匹配路由占比、Top 路由速率/错误/延迟三张表。回答「用户看到的好不好」 |
| `dashboards/grape-db-health.json` | `grape-db-health` | 数据库连接健康：连接数/活跃比、中断与新建连接速率、上限利用率、按 (节点,角色) 明细。回答「连接层是不是健康」 |
| `dashboards/grape-authz.json` | `grape-authz` | 权限判定（PDP）：按 allow/reason 判定速率、拒绝率、decide p95 时延、判定流水落库结果。回答「权限判定是否正常」 |

三张新看板共用变量 `env`（Prometheus 的 `env` 标签）与 `host`/`role`，同一份 JSON 可同时服务多环境，环境选择在顶栏。

## 告警规则

`alerts/alerts-grape-sre.json` 与 `alerts/alerts-grape-logstream.json`（Issue #6680 应用日志断流）是 Grafana 统一告警规则的导出（rule group `grape-sre`，label `severity`/`team`）。
`import-dashboards.sh` 按 `(folder, title)` 幂等 upsert：缺的建、有的改；默认还会回收目标 folder 内仓库
`alerts/*.json` 已不含的规则，使部署机与仓库口径一致（见下「告警规则对齐与迁移」）。

这里原则上**只放 `deploy/alerts.yml` 没覆盖的规则**，避免同一指标出现两套阈值。
Issue #6686 起允许两类例外，都登记退出条件：

- **兜底规则**：`alerts.yml` 在生产未走 `rule_files` 加载、且该指标已构成在线风险时的临时占位。
  退出条件：`alerts.yml` 进入生产加载路径后删除该规则。
- **元告警**：守「必载规则集合本身完整」这条不变量（规则没被加载 ≠ 没人知道）。

| 规则 | 条件 | 持续 | 级别 | 为什么放这里 |
|---|---|---|---|---|
| 业务进程死亡 | `increase(grape_unit_nrestarts_total{role=~"mgmt\|event\|worker\|insight"}[5m]) > 0` | 1m | P1 | 判据换轨（Issue #4567）：scrape `up` 只证明抓取成败，不证明进程存活；真实死亡以 systemd NRestarts 佐证。指标由 `deploy/systemd/grape-worker-watchdog.sh` 按 textfile 写出（`systemctl show -p NRestarts`），经 node_exporter 采集，与业务 `/metrics` 抓取路径解耦——整机抖动不改变该计数，进程被 kill/OOM 后 systemd 拉起时 +1。规则保留序列自带的 `role`/`unit`/`host` 标签，summary 含角色与进程单元；不改写 scrape 侧 `job` 标签语义（`job` 仍标识抓取任务，角色由 `role` 表达） |
| 指标抓取失败 | `min by (host)(up{job=~"grape-.+-(mgmt\|event\|worker\|insight)"}) < 1` **且** `and on(host) (min by (host)(up{job=~"grape-.+-node"}) == 1)` | 3m | P2 | 原「业务进程不可达」P1 的 scrape 判据降级（Issue #4567 档 A/B）：`and on(host)` 主机健康门控把整机失联/抖动的主因交给「节点指标抓取掉线」单条上报，业务角色不再各报一次；`min by (host)` 同机多角色共因合并单条；for 3m 与节点规则同时长。抓取失败≠进程死亡，#4529 型 metrics 端口堵死（进程活着）由本条 P2 承接 |
| 节点指标抓取掉线 | `min by (host)(up{job=~"grape-.+-node"}) < 1` | 3m | P2 | 主机层盲区；for 由 2m 拉齐 3m，消除 provisioning 与生产 180s 口径漂移（Issue #4567 档 C） |
| 入口 5xx 超阈值（排除 RUM 反代） | 排除 `/faro/collect` 与 `/api/faro/collect` 后 5xx 比例 ≥ 0.5% | 5m | P1 | 阈值与 `alerts.yml` 的 `GrapeHTTPErrorRateWarning`（0.5%）一致；差别只在于排除 RUM 反代双前缀（见下） |
| 内存使用率超阈值（92%·15m 慢通道） | `max by (host)(1 - node_memory_MemAvailable_bytes{job=~"grape-.+-node"} / node_memory_MemTotal_bytes{job=~"grape-.+-node"}) > 0.92` | 15m | P2 | 生产 `grape-p2-mem` 口径入库（Issue #4567：规则不再只存 Grafana DB） |
| 内存可用不足（1G·3m 快速通道） | `min by (host)(node_memory_MemAvailable_bytes{job=~"grape-.+-node"}) < 1073741824` | 3m | P2 | 档 C 快速通道：92%·15m 够不到「数分钟打满→回收→再打满」的锯齿曲线（实测 MemAvailable 最低 0.07G 而慢通道恒 Normal）；`MemAvailable < 1G` 持续 3 分钟即报，按因果序先于业务侧症状（抓取超时/OOM 重启）出现。1G 绝对值按 MemTotal≈15G 规格校准，其它规格主机由百分比慢通道兜底 |
| 前端加载看门狗多会话聚合 | `grape-web` 的 `boot-watchdog` 且 `boot_state=app_boot` 事件排除无头/自动化 UA（`browser_name` 含 headless/bot 等 token）后，10m 窗口内 ≥3 个不同 `session_id` | 5m | P2 | 替代仓外规则源 `grape-stall.yaml` 的「单条事件 `for:0s` 即时派单」旧判据（24h 88 次派单噪音）；单会话单条事件恒 Normal 不派单；`for:5m` < 窗口 10m，避免旧日志滑出窗口后永不触发 |

「前端加载看门狗多会话聚合」的规则源是仓外的 `grape-stall.yaml`（运维侧 provisioning 目录，未随仓库入库）；
本目录的 `alerts/alerts-grape-sre.json` 是它在仓库内的等价导出。两者同源，**改一处必须同步另一处**，
否则下次运维侧按 `grape-stall.yaml` 重建/手改时会把导出覆盖回旧判据（Issue #4797）。
| `GrapeWorkerTmpUsageHigh` | `max by (host)(grape_node_tmp_used_ratio) > 0.85` | 10m | warning | 兜底（Issue #6686）：15 台 worker /tmp >85% 曾完全无告警（`alerts.yml` 未进生产 `rule_files`）。0.85 是 0.8/0.9 两档之间的兜底档；退出条件：`alerts.yml` 进入生产加载路径后删除本条 |
| `GrapeAlertRuleSetIncomplete` | `sum(prometheus_rule_group_rules{rule_group=~"grape-(business\|gateway)"}) or vector(0) < 1` | 10m | warning | 元告警（Issue #6686）：`alerts.yml` 的两个规则组未被 Prometheus 加载（或自监控抓取缺失、无法证明已加载）时 firing，见下「必载 alertname 自检」 |
| 应用日志断流 | beta/prod × 四服务的 Loki `absent_over_time(...[10m])` 并集，无序列=OK | 2m | P2 | 本行 `execErrState=Alerting` 为有意设计（Loki 查询失败不得读作健康），与同表其余规则的 execErrState=OK 相反；网关不纳入（有独立指标，取舍见 `deploy/README.md`）；触发/恢复验证见 `deploy/README.md`「日志采集链路与 Loki 自检」 |

### 告警规则对齐与迁移（Issue #4567）

`import-dashboards.sh` 以仓库 `alerts/*.json` 的规则标题清单为准：默认先按 `(folder, title)` upsert 全部规则，再删除目标 folder（`GRAFANA_FOLDER`，默认 `Grape`）内不在清单中的规则；其它 folder 不碰。任一 `alerts/*.json` 同步失败、目标 folder 未解析、规则列表 GET 失败或返回非数组时，跳过下线并非 0 退出（fail-closed：新规则没建好不删旧 P1，规则集合无法证明就拒绝删除）。`--check` 只报告将下线的标题，不删除；`--no-prune-alerts` 显式保留目标 folder 内手工临时规则（不执行下线）。

判据换轨后，生产 Grafana 里 DB 直存的旧标题（「业务进程不可达」P1、旧版 `grape-p2-mem`）会与新规则新旧双报，按下面顺序迁移：

```bash
# 先只查不删：核对将下线的标题
GRAFANA_URL=http://<grafana-host>:3000 bash deploy/grafana/import-dashboards.sh --check
# 确认无误后执行同步 + 回收（默认）
GRAFANA_URL=http://<grafana-host>:3000 bash deploy/grafana/import-dashboards.sh
# 需要保留手工临时规则时
GRAFANA_URL=http://<grafana-host>:3000 bash deploy/grafana/import-dashboards.sh --no-prune-alerts
```

「业务进程死亡」依赖 textfile 指标链路：watchdog 每个探活周期写 `grape_unit_nrestarts_total{unit,role}`（四角色单元默认 `grape@{mgmt,event,worker,insight}.service`，可用 `GRAPE_WATCHDOG_NRESTARTS_UNITS` 覆写；worker 既有 `grape_worker_unit_nrestarts_total` 保留），SRE 需把该 textfile 目录挂进 node_exporter 采集（与 #4438 的 `watchdog.prom` 同一条链路）。`systemctl show` 瞬态失败/空值时沿用上一有效值（缓存 `$STATE_DIR/nrestarts.<unit>`），无历史则本轮不输出该样本，不写 0。所有 `systemctl show` 调用受 `GRAPE_WATCHDOG_SYSTEMCTL_TIMEOUT`（默认 3s）保护。分机部署时 watchdog 只覆盖本机存在的单元，未部署单元报 0 或无样本，不产生误报；`up{job=~"grape-.+-node"}` 的门控/节点规则与四角色业务 job 命名（`grape-.+-(mgmt|event|worker|insight)`）为既有约定。

任务卡死、任务队列积压、任务失败率、DB 连接池使用率、DB 中断连接这五条已经在 `deploy/alerts.yml` 里，
**不要在这里复制一份**（同一指标两套阈值必然漂移）。`alerts.yml` 没被加载的环境，按它的头部注释启用：

```bash
promtool check rules deploy/alerts.yml
# 在 prometheus.yml 里加 rule_files: [ /path/to/alerts.yml ]，然后 SIGHUP
```

两条例外的 title 用 alertname（`GrapeWorkerTmpUsageHigh` / `GrapeAlertRuleSetIncomplete`）
而不是中文描述：Grafana 侧 alertname 即规则 title，title 与 `expected-alertnames.txt` 的清单名
不一致，自检就永远红。存量三条中文 title 不进清单，不受影响。

## 必载 alertname 自检（expected-alertnames.txt）

`alerts/expected-alertnames.txt` 登记「生产缺了必须立刻知道」的 alertname。`--check` 取
Prometheus `/api/v1/rules`（已加载告警规则的 alertname）∪ Grafana
`/api/v1/provisioning/alert-rules`（规则 title）的**并集**与清单求差：缺失逐条打印并以
非 0 退出；任一 API 不可达同样非 0（fail-closed —— 无法证明完整不得算通过）。
Loki ruler 的规则不在这个并集里（`expected-loki-alertnames.txt` 单独登记、单独求差，
见 `deploy/README.md`「日志类故障告警」）。Prometheus 地址用 `PROM_URL` 覆盖（默认
`127.0.0.1:9090`），Loki 地址用 `LOKI_URL` 覆盖（默认 `127.0.0.1:3100`），多租户用
`LOKI_ORG_ID` 注入 `X-Scope-OrgID`：

```bash
GRAFANA_URL=http://<grafana-host>:3000 PROM_URL=http://<prom-host>:9090 \
LOKI_URL=http://<loki-host>:3100 \
  bash deploy/grafana/import-dashboards.sh --check
```

清单维护口径（详见文件头注释）：只登记必载名字，**不塞 `alerts.yml` 全量**——生产有意只加载
一部分，全量清单会常报（告警疲劳）；Prometheus 侧名字对 `alerts.yml` 的 `alert:`，Grafana 侧
名字对 provisioning title，拼错即永远红。

分工：元告警 `GrapeAlertRuleSetIncomplete` 把「规则组未被加载」变成持续值守告警（能盯但只到
规则组粒度）；`--check` 做逐条精确 diff（能定位但要人来跑）。两者互补不重复。

看板里的数值口径都有出处，不是拍脑袋：

- 「错误预算剩余（99% · 7d）」的目标 99% 取自 `src/domains/insight/observability/slo.py` 的默认 `target`（0.99），
  窗口用 7 天（数据保留期内的滚动窗口），不是另外发明一个 SLO。
- 「入口 5xx 超阈值」的 0.5% 与 `deploy/alerts.yml` 的 `GrapeHTTPErrorRateWarning` 同口径
  （`alerts.yml` 的 Critical 为 2%；Grafana 侧这一条只覆盖排除 RUM 反代双前缀的口径）。
- `grape_db_*` 的聚合用 `max()`：这些值取自 MySQL `SHOW GLOBAL STATUS`，每个进程都会把同一份数字报一遍，
  用 `sum()` 会把真实值放大 N 倍（实测把 48/min 显示成 384/min）。

注意：`/faro/collect` 与 `/api/faro/collect`（新旧前端产物）在 `GRAPE_FARO_UPSTREAM` 未配置时均回 204 + `X-Grape-Faro: disabled`（feature-off 分支），不再产生 5xx。
5xx 面板与告警仍用 `route!~"(/api)?/faro/collect"` 同时排除双前缀，「RUM 反代 503」面板（`route=~"(/api)?/faro/collect"`）应为 0；持续 > 0 说明端点又回到了 5xx。

## 数据源 uid 不是固定的

Grafana 用 API 建数据源时给的 uid 是随机的（例如 `PBFA97CFB590B2093`），而看板 JSON 里按 uid 引用。
`import-dashboards.sh` 导入前会按**数据源类型**把看板里的 uid 改写成目标环境的实际 uid：

```bash
GRAFANA_URL=http://<host>:3000 GRAFANA_AUTH=admin:pw \
GRAFANA_DS_PROM_UID=<prom uid> GRAFANA_DS_LOKI_UID=<loki uid> GRAFANA_DS_TEMPO_UID=<tempo uid> \
bash deploy/grafana/import-dashboards.sh
```

不设这三个变量就用 `prometheus`/`loki`/`tempo` 当默认 uid（与 `_ensure_ds` 建出来的一致）。
脚本按 uid **和 name** 双重判重，已经存在同名数据源时不会再报一次假失败。

告警规则走同一套映射：`alerts/*.json` 里写 `prometheus`，导入时按类型换成目标环境的 uid；
规则归属的 folder 由 `GRAFANA_FOLDER`（默认 `Grape`）决定，**导入不会回写 repo 里的 JSON**——
仓库文件始终是「与环境无关的源」，环境差异只体现在运行时的映射参数上。

`--check` 覆盖看板与规则两侧（只报存在/缺失，不比对内容；默认下线会报告目标 folder 内将回收的退役规则，但不删除），并做必载 alertname 清单自检
（Prometheus∪Grafana 并集对 `expected-alertnames.txt`、Loki ruler 对
`expected-loki-alertnames.txt` 分别求差；缺失或任一 API 不可达均非 0，Loki 地址用
`LOKI_URL`/`LOKI_ORG_ID` 覆盖）；任何一项导入失败，脚本以非 0 退出，
不会在失败后照样打印「完成」。

## 新增看板的做法

```bash
# 1) 在 Grafana UI 里调好，导出 JSON（Share → Export）
# 2) 确认 uid 是稳定字符串（不要留空，否则重建后 uid 变化，脚本会重复建）
# 3) 放进 dashboards/，跑一次 import 验证幂等
bash deploy/grafana/import-dashboards.sh --check
```

约定：

- **uid 必须显式写死**（如 `grape-gsb-bus`），不能留空——空 uid 每次导入都会新建一份。
- 看板只用固定 uid 的数据源（`prometheus` / `loki` / `tempo` / `grape-mysql`），不要用变量或"默认数据源"，否则换环境后面板全空。
- 中文标题 + 判读说明（最后一个 markdown 面板写清"这块看板回答什么问题"），方便别人接手时不用猜。

## GSB 看板的现状（重要）

`grape-gsb-bus` 现在大部分面板是 "No data"，这是**真实情况**而不是面板坏了：

```
grape_gsb_client_* 只在 contracts/remote/*_remote.py 的 RemoteProvider(HTTP) 模式被调用。
当前跨域走的是：
  读  → owner 域 *_any 原语（DSN 直连）
  写  → outbox 异步写回
RemoteProvider 自身有回环风险（provider.py 注释：同域调用会 HTTP 打回自己），所以未启用。
```

所以"通过 GSB 的调用占比"现在是 0。这块看板的作用是**基线**：将来如果有人把跨域调用从 DSN 直连改成 RemoteProvider，占比会从 0 跳起来，那时一眼能看出边界被重划了。
