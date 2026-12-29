# 部署（四进程 / 分域库）

## 网关端口事实源与上游归属（Issue #3764）

四进程端口只有一个事实源：`scripts/deploy_preflight.py::UPSTREAM_ROLE_PORT`
（mgmt/event/worker/insight = 38081/38082/38083/38084），与
`deploy/nginx-grape-cluster.conf`、`scripts/restart-four-process.sh`、
`scripts/install-grape-systemd.sh`、`deploy/systemd/grape-*.service` 静态单元
完全一致。nginx 配置只允许引用这套端口，
不得另起一套（历史上 `nginx-grape-four-process.conf` 与 `deploy/systemd/` 静态单元曾是
38080–38083，`/api/runtime` 打到 38082 event，已在 Issue #3764 对齐）。

| 配置 | 适用场景 | 入口 |
|---|---|---|
| `nginx-grape-cluster.conf` | 四进程同机部署（基线） | `:38080` 明文 |
| `nginx-grape-four-process.conf` | 需要 443/SSL、按路径分流的四进程部署 | `:443`（80→443 跳转） |
| `nginx-grape-compose.conf` | 容器编排内网反代（端口自洽） | compose 内网 |

**compose 变体口径**：`nginx-grape-compose.conf` 的 upstream 指向 compose 服务名
（`grape-worker-server` 等），端口随 `docker-compose.yml` 自洽
（mgmt/event/worker/insight = 38080/38081/38082/38083），**不适用**主机四进程的
38081–38084 基线，因此校验只认「`/api/runtime*` 指向 worker 角色」
（upstream/主机名含 `worker`），不比较绝对端口，**也不需要** `--ports`。
`--ports` 仅用于主机上 `127.0.0.1` 拓扑的过渡口径（如 001 的 8081–8084）。
`deploy/nginx-grape.conf` 是已废弃的三进程 38080–38082 布局，门禁按其自身端口口径
（`--ports mgmt=38080,event=38081,worker=38082`）校验，只防 `/api/runtime*` 漂移；
新部署请勿使用。

**必备 location 在场性口径（Issue #5182）**：预检对**在用四进程模板**逐前缀点名缺失
（`/api/tasks/`、`/api/runs/`、`/api/chat/`、`/api/a2a`、`/api/dashboard/`、`/api/obs/`、
`/api/search/`、`/api/latency/`、`/api/pipeline/handoff` 等，`/api/runtime*` 另有硬失败
断言），但只记 `WARN(缺 location …)`、不改预检整体 PASS/FAIL——**发布硬拦以 CI 为准**：
`tests/api/test_contract_groups_cover_baseline.py` 对在用模板断言 `/api/runs/` 必须反代
worker，漏改任一份即红。已废弃三进程模板按其**文件头** `[DEPRECATED]` 声明跳过该项
（正文注释里提到旧布局不算声明）。

**关键约束**：`/api/runtime*`（含 `/api/runtime/install`、
`/api/runtime/tasks/.../status`）的 `proxy_pass` 上游必须是 **worker** 进程端口
（基线 38083）。指到业务 API 端口 8181 或其他进程端口会在 claim/install 上表现为
405/502，且占满网关 error 日志。

部署前与现网核查：

```bash
# 部署预检（无配置自动探测 /etc/nginx/conf.d/grape*.conf，探测不到则 skip）
python3 scripts/deploy_preflight.py --db-path data/sessions.db --role mgmt \
  --nginx-conf /etc/nginx/conf.d/grape.conf

# 也可直接喂 nginx -T 转储（与 --nginx-conf 等价）
nginx -T > /tmp/nginx-T.txt
python3 scripts/deploy_preflight.py --nginx-dump /tmp/nginx-T.txt

# 只读收敛校验（供 sre 在 001 执行，幂等无副作用；退出码 0 = 上游归属正确）
python3 scripts/verify_nginx_upstream.py --nginx-conf /etc/nginx/conf.d/grape.conf

# 过渡口径（如 001 仍为 8081–8084 / 8083）用 --ports 或 GRAPE_PROCESS_PORTS 覆盖
python3 scripts/verify_nginx_upstream.py --ports mgmt=8081,event=8082,worker=8083,insight=8084
```

**自动路径（Issue #3764）**：`make deploy-preflight` 校验仓库三套在用配置并探测本机
nginx；`deploy/deploy3db.sh` 与 `scripts/restart-four-process.sh` 在重启前调用
`scripts/verify_nginx_upstream.py`，非 0 立即中止部署。过渡端口请写入 `.env` 的
`GRAPE_PROCESS_PORTS=...`（两脚本都会 source `.env`），或临时用
`GRAPE_NGINX_CONF=...` 指定待检配置。

> **断言边界（peers include）**：以上校验只解析配置文件内的字面 upstream `server`
> 行；`include /etc/nginx/conf.d/grape-worker-peers.conf*` 注入的对等 worker 端点
> 为人工维护文件，**不在断言覆盖内**（写错端口不会触发 FAIL）。部署时请对
> peers 文件单独核对（`nginx -T` 转储会展开 include，可喂给
> `verify_nginx_upstream.py --nginx-dump` 人工复核其中的 worker 端点端口）。

> `deploy/nginx-grape.conf` 是单入口历史上的 38080–38082 布局，不在上述四进程口径内，
> 新部署请勿使用。

## 顺序（不可颠倒）：迁移 → 视图修复 → 复核 → 重启

分域部署下，非归属库通过跨库视图读 owner 基表；视图列是**建视图时的快照**。
迁移在进程 import 期执行（`init_database()`），所以：

```bash
# 1) 迁移 + 视图修复 + 复核（fail-closed：非 0 不得重启）
DEVOPS_DB_HOST=... DEVOPS_DB_USER=... DEVOPS_DB_PASSWORD=... \
DEVOPS_DB_NAME=grape_mgmt_db \
  bash scripts/deploy-after-migrate.sh

# 2) 上一步 exit 0 才重启
systemctl restart grape-systemd@mgmt.service grape-systemd@event.service \
                 grape-systemd@worker.service grape-systemd@insight.service
```

`deploy-after-migrate.sh` 依次执行：

1. `init_database()`（幂等迁移）
2. `scripts/domain_view_freshness.py --repair`
   —— 缺列 / 视图多余列 / 缺视图（仅清单内表）/ 类型漂移；孤儿视图只报告
3. 复核（仍有漂移则非 0）

Issue #6605 契约表点名：`grape_t_plugin_registry`（scope/owner_id，迁移
202612040006，owner=mgmt）与 `grape_t_repo_credentials`（owner=insight）已登记
`scripts/view_create_missing_allowlist.txt`；迁移 → `--repair` → 重启的顺序不可颠倒
（进程 import 期跑迁移，先重启只能修到上一版 schema）。rc 回填（SRE 受控：
dry-run → 备份 → apply → verify → stamp）用 `scripts/backfill_repo_bot_credentials.py`，
不在本部署顺序内自动执行。

失败语义：

| 退出码 | 含义 | 处置 |
|---|---|---|
| 3 | 库不可用 / 库族不确定 / 缺 `CREATE VIEW` 权限 | 修环境，**不要重启** |
| 2 | 存在未登记的同名多份基表 | 先定 owner（登记或清理），**不要重启** |
| 1 | 仍有视图漂移 / 孤儿视图 | 按输出逐条处理，**不要重启** |

## 发布包解包 → 预检（不可颠倒，Issue #3756）

后端包解包到部署目录（如 `/opt/grape`）后，**先跑部署预检再起服务**：

```bash
tar xzf grape-backend-<ts>.tar.gz -C /opt/grape
python3 /opt/grape/scripts/deploy_preflight.py \
  --db-path /opt/grape/data/sessions.db --role mgmt \
  --contracts-dir /opt/grape/contracts   # 默认也取 <repo>/contracts
```

预检的 `contracts_registry` 项要求 `contracts/` 整目录随包落盘：
`deprecated_endpoints.json`、`deprecated_exemptions.json`、
`openapi_baseline.json`、`required_operations.json` 与 `released/*.json`。
缺任一件时预检以退出码 1 拦在启动前（运行期 `GET /openapi.json` 会 500 或降级），
**不要跳过预检直接重启**。若契约目录不在默认位置，必须显式传 `--contracts-dir`。

## 清单文件

| 文件 | 作用 |
|---|---|
| `scripts/view_owner_known_duplicates.txt` | 已知"多份基表"登记（owner 不确定 → 不判定、不修复） |
| `scripts/view_create_missing_allowlist.txt` | 允许自动补建缺失视图的表（不在清单内只报告） |
| `scripts/view_narrowed_allowlist.txt` | 有意只暴露部分列的表（不自动补列） |

## 权限前提

修复需在**每个非归属库**具备 `CREATE VIEW`，owner 库具备 `SELECT`；
孤儿视图检测需要 `SHOW VIEW`（否则视图定义不可见，脚本会打印 `[UNKNOWN]` 并在 `--strict` 下失败）。
域账号默认只有 `SELECT/INSERT/UPDATE/DELETE`；部署收尾请用具备 `CREATE VIEW` 的运维账号，
否则脚本以 exit 3 明确失败。

## 缺视图（1146）策略

缺失视图默认**只报告、不判红**（避免 owner-only 新表把部署永久卡住），也不会自动补建；
需要跨域读的表登记到 `scripts/view_create_missing_allowlist.txt` 后由 `--repair` 补建。
需要缺视图即失败时加 `--fail-on-missing-view`。

## 白名单（多份基表）表的视图也会校验

登记的 11 张多份基表仍会校验其非归属库视图：缺少所有副本都有的列 → 失败（owner 需先定）。
各副本之间列集合不一致 → 告警（不阻断），需人工定 owner 后收口。

## 关于 DEFINER

`CREATE OR REPLACE VIEW` 会把视图 DEFINER 重置为执行账号；若线上视图依赖特定 definer
授权，用 `--definer user@host` 显式指定。

## 契约版本与「测试契约通道」（Issue #2784）

- **测试契约通道**：`grape.example.com` 承载**预发布契约**（`info.version` 带
  `a1`/`b1`/`rc1` 后缀，例如 `2.3.0a1`），仅测试环境可查；现网契约是去掉后缀的正式版。
  预发布契约不得直接对现网用户发布，CLI 升级提醒也不会以预发布版本作为升级目标。
- **版本号来源**：所有进程（mgmt / event / worker / insight，以及 webhook-only 入口）
  的 `/openapi.json` 与 `/health` 里的 `version` 都取自
  `src/api/contract_versioning.py::CONTRACT_VERSION`；**不要**在部署脚本或环境变量里
  另设一份契约版本号——四进程之间版本漂移时，CLI 会按不同号的契约来回刷新。
- **变更通知**：契约根 `x-changelog` 给出本次相对现网快照的新增/删除/弃用端点
  （`added` / `removed` / `deprecated`）。基线 `help/api/openapi-baseline.json` 是
  发布产物，随发布构建刷新；部署副本若不带 `help/`，`x-changelog.baseline_available`
  为 `false`、清单为空，属预期降级，不是故障。
- 规则全文（禁跳版、预发布后缀、单一事实源、`x-changelog` 通知）见
  [`CONTRIBUTING.zh.md` §9.4「契约版本号策略」](../CONTRIBUTING.zh.md)。

## 三库模式冷启动（全新实例）

四进程 + 三库（`grape_mgmt` / `grape_runtime` / `grape_insight`）在**三个空库**上不能直接起：
`GRAPE_DOMAIN_LIB=1` 只跑登记的增量迁移，基表来自历史单库时代的 legacy 轨道；而 legacy 建表会被
表归属守卫按域跳过（`meta` 属 runtime，mgmt 进程不建），随后 `_seed_from_json` 写 `meta` 直接
`(1146) Table '...meta' doesn't exist` 启动失败（2026-11-20 实测）。

冷启动按这个顺序：

```bash
# 1) 三个空库（utf8mb4）
#    CREATE DATABASE grape_mgmt|grape_runtime|grape_insight CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

# 2) env 文件（建议 chmod 600）：GRAPE_DOMAIN_LIB=1 + 三条 DSN（口令 URL 编码，parse_dsn 会 unquote）
#    DEVOPS_DB_PASSWORD 写原文（mysql_compat 不解码）

# 3) 每个库按「单库模式 + 归属守卫关闭」一次建齐（幂等，可重复跑）
python scripts/bootstrap_3db.py --env-file ~/.grape-3db.env        # 加 --check 只体检

# 4) 起四进程：mgmt/event/worker/insight，端口 38081-38084，
#    GRAPE_MIGRATION_OWNER 分别 mgmt / runtime / 空 / insight
```

`scripts/bootstrap_3db.py` 会先体检版本台账形状再动手。**被旧的 `scripts/migrate_schemas.py`
改过的库不能用**：那是 schema-split 工具把 `grape_t_schema_migrations` 建成了
`(table_name, target_schema, migrated_at)`，与应用要的 `(version, name, ...)` 形状不同，
`CREATE TABLE IF NOT EXISTS` 会静默跳过 → 版本表读不了 → 退回 legacy → 同样死在 `meta`。
脚本对这类库直接 FAIL 并给处置指引（换新库，或人工改名后重跑并确认迁移重跑的影响）。

## 四进程模式下接入 worker（执行器）

三库/四进程拓扑里 `/api/runtime/*` 挂在 **worker 进程**（默认 38083），不在 mgmt：
`RUNTIME_SERVER_URL` 指错进程时，注册会拿到 `405 Method Not Allowed`、认领也 405，日志像
「平台不处理任务」。正确取值：

```
RUNTIME_SERVER_URL=http://<host>:38083     # worker 进程：register / claim / heartbeat / install
GRAPE_BASE_URL=http://<host>:38081         # mgmt 进程：业务 API（issue / artifacts / settings）
```

凭据作用域决定能领到哪些任务（`service.claim_by_tag` 的 scope 隔离）：

- `scope=global`（机器级，凭据名=主机名）：可领任意 `queued` 任务 —— 一台机器给整个实例当执行器时用它；
- `scope=user`（个人）：只领 `agent_tasks.user_id` 等于该用户的任务；
- `scope=repo`：只领 `owner_id` 对应仓库的任务。

生成方式（明文只回一次）：`POST /api/settings/runtime-credentials {"name": "...", "scope": "global"}`。

> 已知缺口：网页手工建单落下来的 `agent_tasks.user_id` 目前是 `'0'`（未归属），
> 因此 `scope=user` 的引擎**永远领不到**这类任务，表现为任务一直 `queued`。机器级 worker
> 请用 `scope=global`；归属修复另行跟进（需先定建单侧 creator 写入口径）。

## 容器 overlayfs 与 SQLite（Issue #3588）

overlayfs copy-up 可能以「删旧建新」替换 `data/sessions.db-wal` / `-shm`，进程持有的
连接随即失效（`disk I/O error`、接口持续 500）。运行期自愈已内置（失效检测 + 连接重建，
日志 `event=db_stale_detected` / `event=db_reconnect_ok`，`/healthz` 报 `db_status` /
`wal_valid`）。部署建议：

1. 数据目录落持久卷（compose 已挂 `grape-data:/app/data`；裸容器用 `DEVOPS_DB_PATH`
   指到卷内路径），不要让 WAL/SHM 落在容器可写层；
2. 反复触发时可用 `DEVOPS_DB_JOURNAL_MODE=truncate|delete` 规避（默认 `wal` 不变）。

## 跨进程共享卷（沙箱审计，Issue #6618）

容器之间不共享可写层：被一个进程写、被另一个进程读的文件，必须两边挂同一个命名卷，
否则两侧各自看到一份同名文件。沙箱审计就是这个形态——写入方是 worker 进程，读取方是
mgmt 进程的 `/admin/sandbox/audit/{task_id}` 与 `/alerts`。

| 卷 | 容器内路径 | 内容 |
|---|---|---|
| `grape-data` | `/app/data` | SQLite 库 + 审计路径事实 `<data>/state/sandbox-audit-paths.json` |
| `grape-audit` | `/var/log/grape` | 沙箱审计 JSONL、外部 API 审计 JSONL |

审计目录漏挂时，写入方在自己的容器里 `makedirs` 成功并写进容器本地盘，读取方父目录
不存在，查询恒 503 `log_unreadable`（与 `path_unpublished` 是两个独立原因码）。裸容器
部署需要自行把同一宿主目录挂到两类进程的 `/var/log/grape`。

## chat 附件加密（GRAPE_CHAT_FILE_ENC_KEY，Issue #7039）

OBS 对象存储模式下必须配置 `GRAPE_CHAT_FILE_ENC_KEY`，否则 chat 通用附件（`.xlsx/.xlsm/.csv/.txt/.md/.json`）
写入会被拒绝，且启动期告警 / `/readyz` / 错误响应均会指向该变量。

- 生产落点：`/etc/grape/grape.env`（被 `deploy/systemd/*.service` 的 `EnvironmentFile` 引用），文件权限 `0600`；
  docker compose 部署写入仓库根 `.env`（四个服务均通过 `env_file: ../.env` 注入，勿依赖 shell 导出变量）。
- 取值格式：64 位 hex，或 32 字节标准 base64；**禁止**含 `-` / `_` 的 urlsafe base64。
  生成命令：`python3 -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"`
- 共享要求：承载 chat 写路由的进程（mgmt / worker / legacy）以及共享同一 OBS 的**全部实例**必须配置同一把 key；
  修改后需重启相关进程生效（进程内缓存 key 状态，运行期不热加载）。
- 可观测：启动日志输出一次告警或 key 指纹（`sha256[:8]`，不输出 key 本体）；`/readyz` 暴露非阻断项
  `checks.chat_file_enc=ok|missing|invalid`（缺失/非法时仅降级为 `degraded`，不改变 503 判定）；
  拒绝写入的错误码为 `file_encryption_unavailable` 或 `file_encryption_key_invalid`，日志与响应均含
  `MissingEnv=GRAPE_CHAT_FILE_ENC_KEY`。
- 轮换/KMS 方案仍待定（`docs/issue-5214/pending-values.md`），当前只要求共享同一 key 且部署清单可发现。

## 滚动重启 SOP（Issue #3969）

**目标**：单台 worker 重启/升级不再引发 `/api/runtime/*` 全量 502。基线事故为
91s 内 1,178 次 502（详见 [`docs/deployment/worker-restart-slo.md`](../docs/deployment/worker-restart-slo.md)）。

前置：
- 网关 worker upstream 已配置多上游（`/etc/nginx/conf.d/grape-worker-peers.conf`
  注入对等主控 worker 端点）+ `proxy_next_upstream`；`nginx -t` 通过。
- worker systemd 单元已启用 `ExecStop` 摘流脚本与 `ExecStartPost` readiness 门禁；
  `/tmp/grape-worker-draining` 标记存在时 `/readyz` 返回 503。

步骤（**逐台**执行，禁止多台并行）：
1. `systemctl restart grape-worker-server`（ExecStop 会先摘流 → 等待 ≥5s 排空 →
   SIGTERM；启动后 `ExecStartPost` 轮询 `/readyz`）。
2. 观察该台 5 分钟窗口内 `/api/runtime/` 的 502 计数（Loki / `nginx_upstream_502_total`）。
3. **等 502 归零且无新 502 再处理下一台**；若 5min 502 率 >1%，触发
   `GrapeRuntime502RateHigh` 告警，暂停滚动并排查上游可达性/readiness。
4. 全部完成后复核 `/readyz`、runtime 心跳与在线引擎数回到基线。

注：滚动重启只用 `systemctl restart`，不要用 `scripts/restart-four-process.sh`
强杀（会绕过摘流，见脚本自身提示）。

### 拓扑与 worker 端口对应关系

| 网关配置 | 拓扑 | worker 上游 | 说明 |
|---|---|---|---|
| `nginx-grape.conf` | 三进程（A/B/C 同机） | `grape_worker_server` → `127.0.0.1:38082` + peers | 旧三进程反代，已同步多上游/切换 |
| `nginx-grape-four-process.conf` | 四进程（同机 systemd） | `grape_worker_server` → `127.0.0.1:38083` + peers | 生产四进程主配置（worker 已对齐事实源 38083，#3764） |
| `nginx-grape-cluster.conf` | 四进程（集群端口 38081–38084） | `grape_worker` → `127.0.0.1:38083` + cluster peers | 集群端口整体上移一位 |
| `nginx-grape-compose.conf` | Docker Compose | `grape_worker_server` → `grape-worker-server:38082` + peers | 服务名寻址，容器网络；容器端口自洽，不随主机 38081–38084 口径 |

事故现场 `127.0.0.1:8083` 是 master-002 上旧版单进程 worker 端口，与仓库四份配置的
worker 上游端口（38082/38083，four-process 与 cluster 已是 38083）均不匹配；上线前必须
确认该机实际加载的 `conf.d/*.conf` 与 worker 监听端口一致
（`ss -ltnp | grep -E '38083|8083'` + `nginx -T | grep proxy_pass`）。
四份配置现均含 `include /etc/nginx/conf.d/grape-worker-peers.conf*`（缺省仅本机）。

### 502 告警验证（可执行步骤）

```bash
# 1) 语法与抓取自检
nginx -t
curl -s http://127.0.0.1:12345/metrics | grep -E 'nginx_upstream_(502|requests)_total'
# 无输出时：确认 alloy-config.alloy 已加载 prometheus.scrape "alloy_self"

# 2) 故障注入：临时把对端 worker 端口改为拒绝连接，压 /api/runtime/heartbeat
#    （会在 nginx access.log 产生 502 行）
for i in $(seq 1 20); do curl -s -o /dev/null -w '%{http_code}\n' \
  -X POST http://127.0.0.1/api/runtime/heartbeat -H 'Content-Type: application/json' -d '{}'; done

# 3) 规则验证
promtool check rules deploy/alerts.yml
# Prometheus 侧确认指标出现，且 2m 内 502 增量 >50 时 GrapeRuntime502Burst 触发；
# 5m 率 >1% 时 GrapeRuntime502RateHigh 触发。
```

## 生产启用 alerts.yml（rule_files）与必载 alertname 自检（Issue #6686）

`deploy/alerts.yml` 里的告警只有被 Prometheus 真正加载才生效。曾出现 15 台 worker
`/tmp` >85%（峰值 96.7%、tmpfs 占用即钉住物理内存）**完全无告警**：规则都在文件里，
生产的 `prometheus.yml` 没配 `rule_files`。启用步骤：

```bash
promtool check rules deploy/alerts.yml        # 语法与表达式先过
# prometheus.yml 里加 rule_files: [ /path/to/deploy/alerts.yml ]，然后
kill -HUP <prometheus-pid>                     # 或 systemctl reload prometheus
```

加载是否真的生效，用必载 alertname 自检验证：`deploy/grafana/alerts/expected-alertnames.txt`
登记生产必须可见的 alertname；`--check` 取 Prometheus `/api/v1/rules` ∪ Grafana
provisioning alert-rules 的 alertname 并集与清单求差，另对 Loki ruler 与
`expected-loki-alertnames.txt` 单独求差（见「日志类故障告警」），缺失逐条打印并 exit 1，
任一 API 不可达同样 exit 1（fail-closed）：

```bash
GRAFANA_URL=http://<grafana-host>:3000 PROM_URL=http://<prom-host>:9090 \
LOKI_URL=http://<loki-host>:3100 \
  bash deploy/grafana/import-dashboards.sh --check
# 多租户 Loki 用 LOKI_ORG_ID=<org> 注入 X-Scope-OrgID
```

清单里 Grafana 侧两条（`GrapeWorkerTmpUsageHigh`、`GrapeAlertRuleSetIncomplete`）由
`deploy/grafana/import-dashboards.sh` 导入 provisioning 提供——前者是 `alerts.yml`
未进生产加载路径前的 /tmp 兜底（进入加载路径后按登记的退出条件删除），后者是
「规则组未被加载」的元告警。Grafana 侧地址/认证用 `GRAFANA_URL`/`GRAFANA_AUTH` 覆盖，
Loki 侧用 `LOKI_URL`/`LOKI_ORG_ID` 覆盖（默认 `127.0.0.1:3100`）。

## 日志类故障告警（Issue #7415）

三类高频故障只有日志、没有指标可挂，原先全靠人工巡检：405 认领断链（≈12,041 次/小时）、
1054 schema 漂移（≈1,055 条/小时）、release guard fail-open（≈625 条/小时）。
`deploy/loki-rules.yml` 新增三条 Loki 规则（LogQL），由 **Loki ruler** 加载：

| alert | 组 / severity | 阈值 | for |
|---|---|---|---|
| `GrapeRuntimeClaim4xxHigh` | grape-gateway / critical | > 60 次 / 10m | 10m |
| `GrapeDbSchemaDrift1054Logs` | grape-lifecycle / warning | > 20 条 / 10m / 单 host | 10m |
| `GrapeReleaseGuardFailOpenLogs` | grape-lifecycle / warning | > 0 条 / 10m | 5m |

```logql
# 认领链路 4xx-protocol（405 = 路由存在但方法被拒，claim 链断；422 = 派发前被拒）
sum(count_over_time({job="nginx-access", status=~"405|422", path=~"/api/runtime/.*|/api/tasks/.*"}[10m])) > 60
# MySQL 1054 schema 漂移（迁移未执行 → 读写侧恒失败），按实例聚合
sum by (host) (count_over_time({job=~"grape-.*"} |= "Unknown column" |= "1054" [10m])) > 20
# release guard 静默 fail-open（守卫禁用 = 门禁失效，PR 可能投到错的 Issue）
sum(count_over_time({job=~"grape-.*"} |= "release guard: task issue lookup fail-open" [10m])) > 0
```

口径要点：

- **4xx-protocol 只认 `405|422`**，path 限 `/api/runtime/`、`/api/tasks/`，选择子用 access.log 已解析出的
  `status`/`path` label（`deploy/alloy-config.alloy` 把 `runtimes/<id>`、`tasks/<id>` 归一成 `<id>`，前缀不变）。
  普通客户端 4xx（400/401/403/404）不计入；也不能用行过滤 `|~ " 405 "` —— combined 格式里
  `bytes=405`、UA 含 `" 405 "` 的 2xx 会被算成 405。
- **1054 按 `host` 聚合**：同一漂移在 30+ 安装实例各记一遍，`sum(...)` 会把实例数当倍数、阈值被稀释。
  阈值按 `logcli` 实跑分布校准（校准命令见规则注释）。
- **guard 窗口 10m**（原建议 30m）：修复后最多 10m 自动恢复，不因窗口残留反复 firing。

### 下发

ruler 未启用时这些规则一条都不会加载（与「生产启用 alerts.yml」同一类缺口：规则在文件里、
没进加载路径）。local storage 的 ruler 只从 `<storage.local.directory>/<tenant>/` 读取规则文件，
直接放规则根目录不会被扫描；二选一下发（Loki 的规则端点只提供 GET 查询与
`/loki/api/v1/rules` 管理，没有「rules/reload」这类触发重载的调用）：

```bash
# 方式一：ruler API 写入（即时生效，免登 Loki 主机）
# 端点只收单个规则组 {name, interval, rules} 且要求 Content-Type: application/yaml；
# 整份 loki-rules.yml 顶层是 groups: 列表，需按组拆分逐个 POST（否则 ruler 拒收、规则不加载）。
LOKI_URL="${LOKI_URL:-http://<loki-host>:3100}" LOKI_ORG_ID="${LOKI_ORG_ID:-<tenant>}" python3 - <<'PY'
import os, urllib.request, yaml

loki = os.environ["LOKI_URL"].rstrip("/")
headers = {"Content-Type": "application/yaml"}
if os.environ.get("LOKI_ORG_ID"):
    headers["X-Scope-OrgID"] = os.environ["LOKI_ORG_ID"]
for group in yaml.safe_load(open("deploy/loki-rules.yml"))["groups"]:
    req = urllib.request.Request(
        f"{loki}/loki/api/v1/rules/grape",
        data=yaml.safe_dump(group).encode(),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req) as resp:
        print(group["name"], resp.status)
PY
```

```bash
# 方式二：本地文件 + 重载（路径 = <storage.local.directory>/<tenant>/grape.yml）
sudo install -D -o loki -g loki deploy/loki-rules.yml /var/lib/loki/rules/<tenant>/grape.yml
sudo systemctl reload loki                      # 或 kill -HUP <loki-pid>；ruler 也会周期重扫

# 确认已加载
curl -s -H "X-Scope-OrgID: <tenant>" http://127.0.0.1:3100/prometheus/api/v1/rules | grep -c Grape
```

### 已加载自检（fail-closed）

Loki 规则不进 Prometheus `/api/v1/rules`，也不进 Grafana provisioning —— 「生产启用 alerts.yml（rule_files）与必载 alertname 自检」
的并集自检结构上证明不了它们已加载。`deploy/grafana/alerts/expected-loki-alertnames.txt` 单独登记这三个
名字，`--check` 直接查 Loki ruler 并与该清单求差，缺名或 ruler 不可达都非 0 退出：

```bash
LOKI_URL=http://<loki-host>:3100 bash deploy/grafana/import-dashboards.sh --check
# 多租户部署用 LOKI_ORG_ID=<org> 注入 X-Scope-OrgID
```

### 405 规则的静音与到期条件

`GrapeRuntimeClaim4xxHigh` 在 #7000/#6624 修复上线前**会长期 firing**（基线 ≈1.2 万次/小时）。
合并后立刻对它在 Grafana 建 silence，**到期条件 = #7000、#6624 关闭且 405/422 计数观察 1 小时
回落到阈值以下**；复查满足后删除 silence。不要调高阈值或长期静音 —— 那样等于把这条告警退回人工巡检。

### db_lock 背景慢持有的唯一阈值真源

`GrapeDbLockBackgroundSlowHoldLogs`（`deploy/loki-rules.yml`，grape-lifecycle 组）是本现象
**唯一真源**，阈值/窗口只改这一处；aliyun 侧 loki-rules 的同名规则与它保持一致。不要为本现象
另加第二条规则：同现象同阈值的两条规则只会产生重复告警。
## 日志采集链路与 Loki 自检（Issue #6680）

背景：beta（compose 拓扑）四个应用容器日志曾在 Loki 静默 30 天——栈内无任何采集路径，
而外围 alloy 只读宿主机文件，看板/告警呈「无数据」而非「不健康」。每种拓扑的
应用日志链路必须有主，验收必须用 curl 打到 Loki 确认，不能只看采集器进程在跑。

### 各拓扑链路

| 拓扑 | 配置 | 应用日志来源 | Loki 标签口径 |
|---|---|---|---|
| compose（beta，<compose-host>） | `alloy-config.compose.alloy`（栈内 alloy 容器） | `discovery.docker` + `loki.source.docker` 经 docker socket 直读五容器 json-file | `env`/`job` 由 `GRAPE_ENV`/`GRAPE_JOB` 注入（默认 beta/grape-beta，未设时配置内 coalesce 回落），`service_name` 按容器名映射 |
| 四进程（宿主机 systemd） | `alloy-config.alloy` | `/tmp/grape-{mgmt,event,worker,insight}.log` + `/var/log/nginx/*.log`（`local.file_match` + `loki.source.file`） | `job`/`host`；断流告警依赖部署侧注入的 `env`/`service_name` |
| cluster | 同四进程（端口整体 +1） | 同上 | 同上 |

- compose 拓扑的 alloy 服务在 `docker-compose.yml` 内（挂 docker socket 与
  `/var/lib/docker/containers` 均 `:ro`）。`GRAPE_ENV`/`GRAPE_JOB`/`GRAPE_LOKI_URL`
  经栈级 `../.env` 注入（与四个应用服务同一 `env_file` 口径；beta 网段默认
  `http://127.0.0.1:3100/loki/api/v1/push`，在 alloy 配置内 coalesce 回落）——
  prod 网段等覆盖值写在栈级 `../.env`，不要写 compose 文件旁的 `deploy/.env`：
  后者只参与 compose 插值，alloy 的覆盖路径是前者。
- 两份 alloy 配置互不通用：compose 版不要挂到宿主机、宿主机版不要挂进容器栈。
- json-file 轮转（`max-size 50m × 3`）对 socket 直读无影响（Docker API 跟随容器生命周期），
  采集延迟为秒级。

### curl 自检（部署后必须逐条跑，非 0 流才算过）

```bash
LOKI=http://127.0.0.1:3100   # 按环境替换

# 1) 应用日志最近 1h 每服务新增行数——四个 service_name 均应为正数
curl -sG "$LOKI/loki/api/v1/query" --data-urlencode \
  'query=sum by (env, service_name)(count_over_time({env="beta", service_name=~"grape-(mgmt|event|worker|insight)"}[1h]))' \
  | python3 -m json.tool

# 2) 逐服务确认流存在（应看到 stream 非空）
curl -sG "$LOKI/loki/api/v1/query_range" --data-urlencode \
  'query={env="beta", service_name="grape-mgmt"}' \
  --data-urlencode "since=1h" | python3 -m json.tool

# 3) 网关流（对照组，beta 一直有流）
curl -sG "$LOKI/loki/api/v1/query" --data-urlencode \
  'query=sum(count_over_time({env="beta", service_name="nginx-gateway"}[1h]))' \
  | python3 -m json.tool
```

判读：第 1 条结果 `result` 为空数组或某 `service_name` 缺行 = 该组合断流，先查
`docker logs grape-alloy` 与 compose 环境变量，再按下方告警口径处置。

### 断流告警（触发/恢复验证）

`deploy/grafana/alerts/alerts-grape-logstream.json`：Grafana 统一告警（Loki 数据源，
经 `import-dashboards.sh` 幂等导入），表达式为 beta/prod × 四服务的
`absent_over_time({env=…, service_name=…}[10m])` 并集：

- 连续 10 分钟无新增行 → 触发 `P2`，告警实例自带 `(env, service_name)`；
- 全部正常流动 → 查询无序列 → `noDataState=OK`（无数据 ≠ 断流，两者显式区分）；
- 查询失败（Loki 不可达等）→ `execErrState=Alerting`，不允许静默成 OK；
- `for: 2m` 抑抖动，实际检测时延约 12 分钟。

前置条件与覆盖范围：

- **prod 标签注入是前置条件**：beta/prod 组合中的 `env`/`service_name` 标签由采集侧
  （compose：alloy 容器；四进程：部署侧）注入，本仓只钉死 beta。prod 上线前必须先确认
  prod 标签已在流上——注入缺失时 `absent_over_time({env="prod", …})` 恒为 1，四条 prod
  组合会**永久误报**（把「没有 prod 流」当成断流）。自检命令把 `env="beta"` 换成
  `env="prod"` 逐条跑过再开告警。
- **网关不纳入断流告警**（有意取舍）：`nginx-gateway` 已有独立的入口 5xx /
  `nginx_upstream_502_total` 等指标告警覆盖健康面，日志断流只盯四个应用服务。

验证步骤：

```bash
# 1) 导入/核对规则（--check 只查不写）
bash deploy/grafana/import-dashboards.sh --check

# 2) 触发：停采某服务（compose 拓扑：docker stop grape-alloy 或改错 GRAPE_LOKI_URL；
#    四进程：mv /tmp/grape-mgmt.log && touch /tmp/grape-mgmt.log）
#    预期 ~12 分钟后「应用日志断流」对 (env, service_name) 触发

# 3) 恢复：恢复采集路径，规则自动转 OK（无需手工 ack）
```

新增环境/服务名时须同步扩展 absent_over_time 组合，否则断流检测不覆盖新组合。


## 网关发布窗口优雅摘流（Issue #3847）

发布/热加载窗口内曾出现网关对健康 upstream 的 502 风暴（10:12–10:14 共 1,173 次、
5xx 率 1.63%，基线 0.077%）。修复由三部分组成，部署时必须一起下发：

1. **公共 nginx 片段**（放到 `/etc/nginx/conf.d/`，与网关配置同目录）：
   - `nginx-grape-upstream.inc`：每个 `server { }` 内 `include`，提供
     `proxy_next_upstream error timeout http_502 http_503` + `tries 2`、
     `proxy_http_version 1.1`、`Connection ""` 与客户端 `keepalive_timeout 65s`。
   - `nginx-grape-upstream-keepalive.inc`：每个 `upstream { }` 内 `include`，提供
     `keepalive` / `keepalive_timeout 90s`（必须大于客户端侧 65s）。
   - 四份模板（单机 / `-cluster` / `-four-process` / `-compose`）已接入上述 include。
   - ⚠️ **新增/修改反代 location 时必须自带 `proxy_set_header Connection "";`**：
     location 内只要出现任一条 `proxy_set_header`，server 级（片段里）的 Connection
     设置就整体失效，upstream 侧会重新收到 `Connection: close`、keepalive 退化为
     每请求新建连接。WS/SSE 升级类 location 用模板头部的 `map $http_upgrade
     $grape_connection_upgrade` 条件切换（普通请求为空值）。
   - ⚠️ **重试需要 ≥2 个 peer**：nginx 不会把请求重投给同一 peer，单 peer upstream
     下 `tries 2` 是空转。四份模板因此把本机地址声明为两个同址 peer（发布窗口内被
     切断的 GET 可在进程恢复后命中第二次尝试）；多实例部署请改成真实多副本地址。
2. **nginx 优雅退出**：`nginx-worker-shutdown.inc` 必须 include 到主
   `/etc/nginx/nginx.conf` 的 **main 上下文**（`worker_processes` 之后、`events` 之前），
   设置 `worker_shutdown_timeout 30s`；`deploy/systemd/*.service` 已补
   `KillSignal=SIGTERM` / `KillMode=mixed` / `TimeoutStopSec=45` 与之对齐。
   - **原生部署用脚本下发**（幂等，含 `nginx -t` 守卫，失败自动回滚）：
     ```bash
     sudo bash deploy/install-nginx-grape-gateway.sh --dry-run   # 预演
     sudo bash deploy/install-nginx-grape-gateway.sh             # 拷贝 4 个片段 + 补 main include + nginx -t + reload
     ```
     重复执行不会改动内容；`nginx -t` 失败会恢复原主配置并删除本次新拷入的片段。
   - **Compose 部署**：容器内是 nginx 官方镜像，`worker_shutdown_timeout` 属 main 上下文、
     不能放 `conf.d`；该镜像默认 `STOPSIGNAL SIGQUIT`，`docker stop/restart` 即优雅退出，
     无需额外 include。所有服务的排空窗口由 `docker-compose.yml` 的
     `stop_grace_period: 45s` 覆盖（与 systemd `TimeoutStopSec=45` 对齐）。
     若需自定义 main 配置，请另挂载完整 `nginx.conf` 并自行 include 该片段。
3. **发布流程与门禁**：`scripts/deploy-drain.sh` 按「摘流 → 排空 → 退出」执行，
   采样 `/api/health`、`/api/runtime/heartbeat`、`/static/openapi.json`；
   失败率 > 0.5%（`GATEWAY_502_THRESHOLD=0.005`）且失败样本 ≥
   `GATEWAY_MIN_FAILURES`（默认 3）自动回滚。发布前可 `--dry-run` 预演：

   ```bash
   GATEWAY_DRAIN_CMD='<摘流钩子>' GATEWAY_STOP_CMD='systemctl restart grape-server' \
     bash scripts/deploy-drain.sh --dry-run --unit grape-server
   ```

   - **失败率口径 = 5xx（502/503/504…）+ 连接失败**：验收目标是「窗口内 5xx ≤0.5%」，
     只认 502 会把上游过载/超时的 503/504 风暴当成健康（`GATEWAY_502_THRESHOLD`
     是历史变量名，按 5xx 计）。
   - **fail-closed**：未配置 `GATEWAY_DRAIN_CMD` 时拒绝重启（exit 3），确无需摘流的
     单实例直连场景才显式设 `GATEWAY_ALLOW_UNDRAINED=1`；摘流/重启命令失败立即中止。
   - **连接失败计入失败率**：采样时 curl 非 0 退出或 `000`（网关整体不可用）计为失败，
     不会被当成「0 次 502」放行；全部样本均失败时**先于最小样本判定**直接回滚
     （缩窗/少路径采到 3 个样本全失败也不会因「样本不足 30」放行）。
   - **窗口按墙钟计时 + 提前短路**：`GATEWAY_GATE_WINDOW_SECONDS` 是真实秒数，不是
     「循环次数 × 间隔」（curl `-m 5` 超时场景下旧口径会把 60s 窗口拖成约 16 分钟）；
     失败率与失败样本数一达标就立即判定回滚，不跑满窗口。
   - **采样覆盖切流瞬间**：采样器在重启（`GATEWAY_STOP_CMD`）之前后台启动、与重启并行，
     切流/重启窗口内的失败会被采到；采样器异常无输出时门禁自动前台补采一次。
   - 单个偶发 502 不回滚：180 样本窗口下 1 次 502 即 0.56%，基线 0.077% 时会误判成
     发布故障，故比率达标还要求失败样本数达阈值。
   - 告警侧：应用侧 5xx 分级（0.5%/2%）在 `deploy/alerts.yml`，Insight 种子规则
     （`http_error_rate_5xx_warning` / `_critical`）与 Grafana SRE 规则同口径；**网关 502
     规则在 `deploy/loki-rules.yml`**（nginx 502 只进 access.log → Loki，应用指标
     `grape_http_requests_total` 看不到），需由 Loki ruler 加载，阈值同为 0.5%/2%。

> 注意：生产 502 记录落在 `127.0.0.1:8081/8083`，而仓库模板为 `38081/38083`。
> 下发前请先 `nginx -T` 确认生产实际加载的配置与端口映射；若生产另有旁路配置，
> 需同时完成「生产配置与仓库模板对齐」，避免改到未被加载的文件。

## 网关 OTLP TRACE 导出治理（Issue #6709）

现象：nginx-gateway 的 OTel exporter 直连远端 collector，网络闪断时成对刷 ERROR
（约 38 次/小时，详见 `{job="nginx-error"}`）：

```text
[OTLP TRACE HTTP Exporter] ERROR: Export N trace span(s) error: 1
[OTLP HTTP Client] Session state: request send failed.necessary data rewind wasn't possible
[OTLP HTTP Client] Session state: request send failed.Recv failure: Connection reset by peer
```

根因是「请求体已发送、连接被重置后 HTTP client 无法 rewind」，网关侧重试不可能成功；
span 被丢弃 → Tempo 入口链路断链，且除 ERROR 日志外没有任何指标/告警。

### 落点

| 文件 | 作用 |
|---|---|
| `deploy/nginx-grape-otel.conf` | exporter 改指本机 Alloy（`127.0.0.1:4318`），短间隔 5s、小批量 256/2，只做轻量重试 |
| `deploy/alloy-config.alloy` | `loki.process "nginx_otlp_errors"` 从 error.log 派生失败/丢弃 span 指标；Alloy 统一批处理、重试、有界队列转 Tempo |
| `deploy/alerts.yml` | `GrapeNginxGatewayOtlp*` 三条规则（失败/丢弃/collector 不可达） |
| `deploy/loki-rules.yml` | 三类原因各自的日志告警（Loki ruler） |
| `deploy/grafana/dashboards/grape-nginx-otlp.json` | 失败速率、丢弃 span、错误日志看板 |
| `deploy/install-nginx-grape-gateway.sh` | 幂等下发 `nginx-grape-otel.conf`，`nginx -t` 失败随其它片段一起回滚 |

> ⚠️ Compose 用的 `nginx:1.27-alpine` 未内置 `ngx_otel_module`，因此该片段不挂进
> compose 容器；容器化拓扑若需要网关 trace，需构建带模块的镜像后自行挂载该 conf。

### 下发与验证

前置：nginx 构建已加载 `ngx_otel_module`。脚本会自动探测
（`nginx -V` / 主配置 `load_module ...otel`）；未检测到则跳过该片段，避免未知指令让
`nginx -t` 失败。可用 `NGINX_OTEL_MODULE=1` 强制下发、`=0` 跳过。

```bash
# 1) 预演 / 下发（含 upstream、shutdown、otel 四个片段；失败自动回滚）
sudo bash deploy/install-nginx-grape-gateway.sh --dry-run
sudo bash deploy/install-nginx-grape-gateway.sh

# 2) 确认 exporter 已指向本机 Alloy
nginx -T | grep -E 'otel_(exporter|trace|service_name)|4318'
ss -ltnp | grep -E ':4317|:4318'          # Alloy OTLP receiver

# 3) 指标已创建（Alloy 自身 /metrics 由 alloy_self 抓取）
curl -s http://127.0.0.1:12345/metrics \
  | grep -E 'nginx_gateway_otlp_(export_errors_total|dropped_spans_total)'

# 4) Prometheus / Loki 规则语法
promtool check rules deploy/alerts.yml
# LogQL 无 promtool，可在 Grafana Explore 手工跑 expr 验证

# 5) 验收：连续 1h 无导出错误（应为 0）
#    Loki: sum(count_over_time({job="nginx-error"} |~ "OTLP.*(ERROR|request send failed)" [1h]))
```

### 三类失败判定（reason 固定枚举，禁止高基数 label）

| reason | 日志特征 | 处置 |
|---|---|---|
| `connection_reset` | `Recv failure: Connection reset by peer` | 已建连后被对端 RST；确认链路/keepalive，优先由本机 Alloy 承接 |
| `body_not_replayable` | `necessary data rewind wasn't possible` | 请求体不可重放，网关侧重试无意义；改本机 Alloy 短批量 + 重试下沉 |
| `collector_unreachable` | `Connection refused` / `Could not connect` / `timed out` | Alloy/Tempo 不可达；检查 :4318 在听、Alloy→Tempo :4317 网络 |

### 降级与恢复

- **降级（上游 Tempo 短期不可用）**：网关只向本机 Alloy 发送（小 body、短间隔），
  Alloy 用有界内存队列按退避重试；队列满时丢弃最旧批次并计入
  `nginx_gateway_otlp_dropped_spans_total`，网关侧不再逐条刷 ERROR。
- **恢复判定**：连续 1 小时 `{job="nginx-error"} |~ "OTLP.*(ERROR|request send failed)"`
  计数为 0，且 `nginx_gateway_otlp_dropped_spans_total` 增量回落到 0；此时 Tempo 中
  `service.name=grape-nginx-gateway` 的入口 span 恢复可见、日志 `trace_id` 可跳转。
- **回滚**：`nginx-grape-otel.conf` 由安装脚本与其它片段一并备份；`nginx -t` 失败会自动
  恢复旧文件并删除本次新拷入的片段。手工回滚删除该文件后 `nginx -t && nginx -s reload`。

## 鉴权失败预算与 XFF 覆盖式部署次序（Issue #4347）

runtime 鉴权失败预算/封禁以**来源 IP** 为键，默认取 TCP 对端
（`request.client.host`）。`X-Forwarded-For` 仅在「对端落在
`TRUSTED_PROXY_IPS` 内 **且** 请求携带与 `TRUSTED_PROXY_MARK` 匹配的
`X-Grape-Proxy-Mark` 头」时才被采信；未显式配置 `TRUSTED_PROXY_IPS` 或标记头
为空/不匹配时一律只认 TCP 对端（fail-closed）。这要求网关把 XFF 写成**覆盖式**：

```nginx
proxy_set_header X-Forwarded-For $remote_addr;   # 覆盖，不要用 $proxy_add_x_forwarded_for
include conf.d/nginx-grape-proxy-mark.inc;        # proxy_set_header X-Grape-Proxy-Mark "<secret>";
```

四份模板（`nginx-grape.conf` / `nginx-grape-cluster.conf` /
`nginx-grape-four-process.conf` / `nginx-grape-compose.conf`）与
`docker/nginx-site.conf` 已统一为覆盖式并为每个 `proxy_pass` location 接入标记头片段。

**部署次序（不可颠倒）**：先刷新上述 nginx 配置并 `nginx -t && nginx -s reload`，
**再**发布应用。反序发布期间，旧配置的 `$proxy_add_x_forwarded_for` 配合
uvicorn `--forwarded-allow-ips=*` 会让 `request.client.host` 仍取客户端可伪造的
XFF 首段，C1 的伪造面在短窗口内回归。

**SRE 发布检查项**：
- `grep -n 'X-Forwarded-For' /etc/nginx/conf.d/grape*.conf` 结果均为 `$remote_addr`
  （无 `$proxy_add_x_forwarded_for`）；
- 同机 nginx + worker 形态由 systemd 单元下发 `TRUSTED_PROXY_IPS=127.0.0.0/8,::1`；
  `TRUSTED_PROXY_MARK` 须由 `deploy/install-nginx-grape-gateway.sh` 写入
  `/etc/grape/grape.env`（systemd `EnvironmentFile` 读取），未写入/为空时不采信 XFF，
  预算键退化为代理对端 IP（限流仍生效但按代理出口聚合，单个坏客户端可影响全量）；
- `deploy/docker-compose.yml` 按固定 `grape-net` 网段（`172.31.240.0/24`）下发默认可信
  网段，并要求 `TRUSTED_PROXY_MARK` 非空；跨机/外部反代须在 `.env` 显式设置
  `TRUSTED_PROXY_IPS=<代理地址,...>` 与 `TRUSTED_PROXY_MARK=<同一密钥>`，否则只信 TCP 对端。

## 封禁键默认 fail-closed 与反代身份标记头（Issue #6992）

`TRUSTED_PROXY_IPS` **未显式配置时应用不再隐式信任回环网段**：回环可被同机任意进程与
测试 harness 使用，隐式信任会把封禁键交给请求方（伪造 `X-Forwarded-For` 即可把任意受害
IP 拖入封禁）。systemd 同机形态由 `deploy/systemd/grape-*.service` 显式下发
`TRUSTED_PROXY_IPS=127.0.0.0/8,::1`，并从 `EnvironmentFile=/etc/grape/grape.env`
读取 `TRUSTED_PROXY_MARK`；**compose 拓扑不同**——应用看到的对端是网关容器地址而非回环，
回环网段永远匹配不上，返回的封禁键会回落为网关容器地址（全站共享）。
`deploy/docker-compose.yml` 因此为全部服务固定 `grape-net`（`172.31.240.0/24`）并把
`TRUSTED_PROXY_IPS` 默认值取该网段；宿主既有网段冲突时改 subnet 并同步
`TRUSTED_PROXY_IPS`。跨机/外部反代仍以 `.env` 显式覆盖为准。

网段无法区分「同机 nginx 反代」与「同机直连」，故网关额外下发**覆写式**标记头
`X-Grape-Proxy-Mark`（片段 `/etc/nginx/conf.d/nginx-grape-proxy-mark.inc`），应用配置同名 env
`TRUSTED_PROXY_MARK` 后仅在对端在可信网段**且**标记头匹配时才解析 XFF；**标记头为空或
不匹配时一律不采信 XFF，封禁键回落为对端 IP**：

```nginx
include conf.d/nginx-grape-proxy-mark.inc;   # proxy_set_header X-Grape-Proxy-Mark "<secret>";
```

密钥由 `deploy/install-nginx-grape-gateway.sh` 生成并写入片段与 `/etc/grape/grape.env`；
**env 是两处唯一权威**：env 已有值即按现值重建片段（重装不轮换），片段被清理或残留旧值时
也不会另生成一份。compose 路径把 `deploy/nginx-grape-proxy-mark.inc.template` 挂进
`/etc/nginx/templates/`，由 nginx 官方 envsubst 入口按 `TRUSTED_PROXY_MARK` 渲染成片段，
因此 nginx 与 app 两侧同源、不会残留 `CHANGE_ME`；两套 compose 均对
`TRUSTED_PROXY_MARK` 用 `:?` 显式必填（`.env.docker.example` 留空，复制为 `.env` 后须用
`openssl rand -base64 32` 生成填入，未填即拒绝启动）。systemd 单元未写死密钥，由安装
脚本写入 `grape.env` 供 `EnvironmentFile` 读取；未跑安装脚本时 mark 为空，所有经 nginx
请求按代理对端 IP 计数，须补跑脚本后重启。

**对账**：429 响应 `detail.ban_key` / `detail.peer` 与封禁摘要
`ip=<ban_key> ban_key=<ban_key> peer=<真实对端>` 并列输出，可区分实际封禁键与真实 peer。

### 存量主机迁移清单（升级到 fail-closed 后必做）

升级包本身**不会**替存量部署生成标记头或补 env，两项都要人工落位：

1. **重跑网关安装脚本**（生成 `TRUSTED_PROXY_MARK` 并同步写片段与 `/etc/grape/grape.env`）：
   `bash deploy/install-nginx-grape-gateway.sh`。跳过这步的存量主机 `TRUSTED_PROXY_MARK`
   为空，应用不采信 XFF，所有经 nginx 客户端折叠为代理对端单一封禁键（单个坏客户端可
   封禁全量），须补跑后重启进程。
2. **自查 env 两键**：`TRUSTED_PROXY_IPS`（非本仓 systemd/compose 管理的部署，升级后
   env 为空即不采信 XFF，全站客户端折叠为单一封禁键）与 `TRUSTED_PROXY_MARK`（为空时
   同不采信 XFF，见上）。
3. **部署次序**：先刷新网关模板并 `nginx -t && nginx -s reload`（每个 `proxy_pass`
   location 均覆写 XFF 并带标记头片段），再发布应用；升级安装脚本写入 mark 后重启应用。

## 代理头信任收紧与 authz `/v1/*` 默认 fail-closed（Issue #8105）

- **环回判定不再采信转发头**：`src/api/server_common.py` 的 `is_loopback()` / `is_direct_loopback()`
  仅当 TCP 直连对端为回环地址**且**请求不带 `X-Forwarded-For` / `X-Real-IP` 时才为真；
  `/health` `/healthz` `/readyz` `/health/realtime` 与 `InternalAuthMiddleware` 均基于该判定。
  单机模式未配置 `SERVICE_SECRET` 时直连环回免密可用，带任意转发头一律 403；配置了
  `SERVICE_SECRET` 时始终校验 `X-Service-Token`。
- **uvicorn 不从转发头改写对端**：`deploy/docker-compose.yml` 四个应用服务与单容器
  `deploy/Dockerfile` 均固定 `--no-proxy-headers`（Issue #6992），不写 `--forwarded-allow-ips=*`。
  仅当显式传入 `--proxy-headers` 时，`deploy/hosted/entrypoint.sh` 按
  `GRAPE_FORWARDED_ALLOW_IPS`（默认 `127.0.0.1`）补 `--forwarded-allow-ips`，不得使用通配。
- **四份 nginx 模板逐 location 写全覆盖式转发头**：每个 `proxy_pass` location 均显式写
  `X-Forwarded-For $remote_addr`、`X-Real-IP $remote_addr`、`X-Forwarded-Proto $scheme`、
  `X-Forwarded-Host $host`（nginx `proxy_set_header` 按层级整体覆盖，缺行不能靠 server 级兜底）；
  逐模板校验：`pytest tests/contracts/test_issue_3847_gateway_graceful.py -k forwarded_headers`。
- **authz `/v1/*` 默认 fail-closed**：未配置 `GRAPE_AUTHZ_TOKEN` 时返回 503，令牌比较使用
  `hmac.compare_digest`；仅显式设置 `GRAPE_AUTHZ_ALLOW_LOOPBACK=1` 且为真实直连环回
  （不带 `X-Forwarded-For` / `X-Real-IP`）时允许免令牌调试。上线前在仓库根 `.env`
  （Compose 经 `env_file`；systemd 经 `/etc/grape/grape.env`）配置强随机 `GRAPE_AUTHZ_TOKEN`，
  调用方以 `X-Authz-Token` 携带同一值；见 `.env.example`。
- **健康面**：authz `GET /health` 不经过 `require_service`，未配令牌仍返回 200；
  应用侧 `/health` `/healthz` `/readyz` 只接受直连环回（经 nginx 携带转发头返回 403），
  故容器/主机健康检查必须直连后端端口（如 `http://127.0.0.1:38080/api/health`），不得走网关入口。

## 网关通用防护：per-IP 限流 + 扫描特征直拦 + 4xx 降噪（Issue #4181）

事故（2026-11-24 10:59:54–11:00:31 CST）：单 IP `203.0.113.44` 在 37 秒内打 1,334 次
（≈35 req/s、1,181 条不同路径、1,291 个 404、0 次被拦），其中 1,291 条探测 404 占该小时
网关 404 的 55% —— 网关既无通用限流，探测噪声又把「网关 404」指标打成不可判读。

四份网关配置（`nginx-grape*.conf`）现均含两层防护，**不需要**再改线上 `/etc/nginx/conf.d/`
临时文件（那是会随重装回退的）：

| 层 | 配置 | 行为 |
|---|---|---|
| 扫描特征直拦 | `map $uri $grape_scan_path` + `map $request_uri $grape_scan_raw` + `error_page 418 = @grape_scanner_block` | 命中 → `return 444`（断连，不回包），记录只写 `/var/log/nginx/scanner.log` |
| 全站 per-IP 限速 | `limit_req_zone $binary_remote_addr zone=grape_perip:10m rate=20r/s` + `limit_req zone=grape_perip burst=40 nodelay` | 超限 → `429`（对外可见、用户可重试） |

要点：

- **444 不进 `access.log`**，所以不进 Loki —— `{job="nginx-access", status="404"}` 的计数与
  warn 通道不再被探测污染；`scanner.log` 保留按 IP 聚合的证据，供封禁与探测强度告警。
- **限速阈值** 20r/s + burst 40 是「卡住 35 req/s 扫描、又不打断单页 SPA 并发首屏」的折中；
  上线后按 `nginx_gateway_status_total{status="429"}` 的 path 分布决定是否调 burst。
- **前置条件**：`/var/log/nginx/` 必须存在（发行版包与 nginx 官方镜像自带；自定义 prefix
  部署先 `sudo install -d -m 0755 /var/log/nginx`），否则 nginx 启动即
  `[emerg] open() "/var/log/nginx/scanner.log" failed`。
- **一次只装一份网关配置**：四份模板各自声明 `limit_req_zone` / `map`，同一 nginx 里装两份
  会报 `duplicate zone` / 变量重定义（与既有 `map $http_upgrade` 同一约束）。

### 下发与验证

```bash
# 1) 语法（四份模板同一套逻辑，下线前务必用线上实际加载的那份）
sudo cp deploy/nginx-grape-four-process.conf /etc/nginx/conf.d/grape.conf   # 按实际拓扑选一份
sudo nginx -t && sudo nginx -s reload

# 2) 扫描特征被直拦（444 是断连，curl 输出 000）
curl -s -o /dev/null -w '%{http_code}\n' https://www.grapedev.cn/jmx-console/HtmlAdaptor   # 000
curl -s -o /dev/null -w '%{http_code}\n' https://www.grapedev.cn/.env                     # 000
sudo tail -n 5 /var/log/nginx/scanner.log          # 出现 444 行；access.log 里没有 444

# 3) 正常业务不受影响（首页/契约/核心接口）
for u in / /openapi.json /api/issues/1 /api/runtime/heartbeat; do
  curl -s -o /dev/null -w "%{http_code}  $u\n" "https://www.grapedev.cn$u"
done

# 4) 限速生效（同 IP 突发 120 次，应出现 429 且仍是可用状态而非断连）
seq 1 120 | xargs -P 20 -I{} curl -s -o /dev/null -w '%{http_code}\n' \
  https://www.grapedev.cn/api/issues/1 | sort | uniq -c

# 5) 指标与告警
curl -s http://127.0.0.1:12345/metrics | grep -E 'nginx_scanner_blocks_total|nginx_gateway_status_total'
promtool check rules deploy/alerts.yml     # grape-gateway 组三条规则
```

### 观测与告警（探测 / 业务分线）

| 信号 | 来源 | 告警（`deploy/alerts.yml`） | 用途 |
|---|---|---|---|
| 444 扫描直拦 | `/var/log/nginx/scanner.log` → alloy → `nginx_scanner_blocks_total` | `GrapeGatewayScannerBlockBurst`（>200/5m） | 探测强度；按 IP 封禁 |
| 429 限流超限 | `access.log` → `nginx_gateway_status_total{status="429"}` | `GrapeGatewayRateLimitedBurst`（>100/5m） | 探测或阈值偏紧 |
| 404 业务缺失 | `access.log` → `nginx_gateway_status_total{status="404"}` | `GrapeGatewayBusinessNotFoundBurst`（>300/5m） | 真实路由/前端资源缺失 |

Loki 侧查询（探测已被拦在网关，剩下的 4xx 是业务侧）：

```logql
# 业务 404 的 path 分布（探测 404 已 444 拦掉，不再混在里面）
sum by (path) (count_over_time({job="nginx-access", status="404", path=~"/api/.*"}[5m]))
# 被限速的请求落在哪些 path 上（判断是探测还是阈值偏紧）
sum by (path) (count_over_time({job="nginx-access", status="429"}[5m]))
```

探测行本身**不在 Loki**（只写 `scanner.log`），要看原始证据：`sudo tail -n 500 /var/log/nginx/scanner.log`
按 `remote_addr` 聚合。

> ⚠️ **改 `deploy/alloy-config.alloy` 的 `metric.counter` 时注意**：不写 `source` 就必须写
> `match_all = true`。`match_all = false` 时 alloy 不是「统计到达该 stage 的日志」，而是到
> extracted map 里取 `source`（缺省 = 指标名），取不到就一条序列都不产生 → 指标不创建、
> 上面的告警永远无数据（`/metrics` 里 grep 不到该名字）。过滤条件交给外层 `stage.match`
> 选择子，`match_all = true` 不会让未匹配的日志被计入。契约看护：
> `tests/contracts/test_issue_4181_gateway_protection.py::TestAlloyPipeline::test_counters_without_source_must_match_all`。

### 自动封禁（fail2ban 模板，运维执行）

`deploy/fail2ban/` 提供 filter + jail + 安装验证文档：`grape-gateway-scan`（读 `scanner.log`，
20 次/60s 封 1h）与 `grape-gateway-ratelimit`（读 `access.log`，200 次/60s 封 10min），
`ignoreip` 放行回环与内网段（worker/主控经内网访问网关，误封会断派发链路）。
完整步骤见 `deploy/fail2ban/README.md`。

## 前端 RUM（Faro）上报链路：启用 / 禁用（Issue #6619）

前端 SDK 上报同源 `/faro/collect`（旧产物 `/api/faro/collect`），由页面进程反代到
Grafana Alloy 的 `faro.receiver`。唯一开关是环境变量 `GRAPE_FARO_UPSTREAM`，
**默认留空 = 未启用**，前端不初始化 SDK、服务端也不回 5xx。

| 期望状态 | 操作 | 页面/网关表现 |
|---|---|---|
| 未启用（默认） | `GRAPE_FARO_UPSTREAM` 留空，重启页面进程 | shell HTML 不含 faro 脚本，`__FEATURES__.rum=false` / `__FARO_ENABLED__=false`；`POST /faro/collect` → 204 + `X-Grape-Faro: disabled` + `Retry-After`（缓存旧页面的客户端同样不会打出 5xx） |
| 启用 | `GRAPE_FARO_UPSTREAM=http://127.0.0.1:12347/collect`（Alloy faro.receiver 地址），重启页面进程 | 脚本回注、上报生效；上游 5xx / 不可达 → 204 + `X-Grape-Faro: degraded` + `X-Grape-Faro-Reason: upstream_unavailable` + `Retry-After` |

可选：`GRAPE_FARO_MAX_BODY`（单次上报体上限，默认 262144）、
`GRAPE_FARO_STRICT_ORIGIN`（同源校验，默认开；本地调试可置 0）。
详见 `.env.example` 的同名段落。

### beta 启用步骤

1. 确认 Alloy 侧已有 `faro.receiver`（未配置时先补，端口与 `GRAPE_FARO_UPSTREAM` 对齐）。
2. 在 beta 的 env 文件写入 `GRAPE_FARO_UPSTREAM`，重启页面进程（A 进程 / 单进程）。
3. 验证启用：`curl -i -X POST https://<beta-host>/faro/collect -H 'content-type: application/json' -d '{"events":[]}'`
   → `204`，无 `X-Grape-Faro` 或值为 `degraded`；浏览器 devtools 里 `/faro/collect` 有数据入站。
4. 验证禁用：注释掉该变量并重启 → 同上请求回 `204` + `X-Grape-Faro: disabled`，
   shell HTML 中 `grep -c 'faro-web-sdk.iife.js'` 为 0。

### 降噪与观测

- 未启用是配置状态而非事故：请求全程 204，网关 access log 不会出现 5xx，错误率与告警不受影响。
- 启用后的失败仍可定位，日志按 reason 检索（`upstream_unavailable` 为 warning 级）：
  ```logql
  {job="grape"} |= "faro collect" |~ "reason=upstream_unavailable"
  ```
  `faro_disabled` 仅在未启用时以 debug 级输出，不纳入上面的失败检索。
- 启用后上游持续 5xx 属真故障，但按 best-effort 降级为 204，不会污染业务 5xx 率——
  排查请走上面的日志，而不是网关状态码分布。
