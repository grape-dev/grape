# 人工安装指南

## 环境要求

| 组件 | 版本要求 | 说明 |
| --- | --- | --- |
| **Python** | >= 3.10（必须） | 主服务与 devbox sandbox 均要求 Python 3.10+（新式类型注解/语法依赖；低于 3.10 启动会显式提示并退出） |
| **Node.js + npm** | `^20.19.0` / `>=22.12.0` | 从源码构建前端时需要 |
| **Git** | 任意较新版本 | |

## 本地快速启动

从 [GitCode](https://gitcode.com/grape-dev/grape.git) 或 [GitHub](https://github.com/grape-dev/grape.git) 克隆仓库，进入项目根目录。已下载源码可跳过克隆。

```sh
git clone https://gitcode.com/grape-dev/grape.git
cd grape
```

- **Windows**：双击 `start.bat`，或在 PowerShell 运行 `python quickstart.py --foreground`。
- **macOS / Linux**：运行 `python3 quickstart.py --foreground`。

脚本会创建 `.venv`、安装依赖、按需构建前端并执行自检。服务就绪后打开 [登录页](http://localhost:3000)。按 `Ctrl+C` 停止服务。去掉 `--foreground` 可在后台运行，日志写入 `logs/start.log`。需要阿里云 PyPI 镜像时加 `--mirror`。

如需调整启动等待，请在运行脚本前设置环境变量，取值须为有限正数，单位为秒。

| 环境变量 | 默认值 | 取值依据 |
| --- | --- | --- |
| `GRAPE_QUICKSTART_POLL_INTERVAL` | 1 | 沿用 [本地多进程启动脚本](scripts/dev_four_process.sh) 的重试间隔，避免服务未就绪时连续发送请求。 |
| `GRAPE_QUICKSTART_PROBE_TIMEOUT` | 5 | 沿用 [Compose 管理服务](compose.yaml) 的健康检查超时。单次探测最多使用剩余的启动预算。 |
| `GRAPE_QUICKSTART_STOP_TIMEOUT` | 45 | 启动超时后沿用 [主服务的 systemd 停机窗口](deploy/systemd/grape-server.service)。生产模式启用摘流时，默认排空 5 秒，随后依次等待 main 和 webhook，各最多 20 秒。 |

调整生产环境的摘流或关停时间后，启动器的停止等待时间应至少覆盖 `GRAPE_DRAIN_SECONDS + 2 × GRAPE_STOP_TIMEOUT`。Windows 通过 `taskkill /T /F` 直接终止进程树。

以下手动安装步骤供需要自行管理环境的用户使用。已用脚本启动的用户可直接查看[平台配置](docs/CONFIGURATION.zh.md)。

## 手动安装 · Windows（PowerShell）

```powershell
git clone https://github.com/grape-dev/grape.git
cd grape
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
New-Item -ItemType Directory -Force -Path data

# 前端构建（必须）：产物 src/api/frontend/static-dist 由 /static-vue 提供
cd src\api\frontend\app
npm ci
npm run build
cd ..\..\..\..

python -m src.api.run --dev    # 开发模式，打开 http://localhost:3000
```

> 未构建前端时 /static-vue 不会挂载，CSS/JS 请求回落到 HTML，页面无样式。

**clone 报 `not found`，URL 里出现 `gh-proxy` 之类代理域名**

机器上装过「GitHub 加速」类工具时，git 的 `insteadOf` 规则会把 `https://github.com/` 改写到失效地址（`github.ab.com` 这类错域名会让所有 clone 一起失败）。先自检规则及其来源：

```powershell
git config --list --show-origin | Select-String insteadOf
```

清掉失效规则，然后重跑上面的命令：

```powershell
git config --global --unset-all "url.https://gh-proxy.com/https://github.ab.com/.insteadOf"
```

规则来自 `--system` 时改用 `--system`（需管理员 PowerShell）；只写在某个仓库的 `.git/config` 时，进该仓库执行不带作用域的 `git config --unset-all`。

## 手动安装 · macOS / Linux

```bash
git clone https://github.com/grape-dev/grape.git && cd grape

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt                      # 完整依赖（含 OBS/MySQL/飞书）

cp .env.example .env && mkdir -p data

# 前端构建（必须）：产物 src/api/frontend/static-dist 由 /static-vue 提供
(cd src/api/frontend/app && npm ci && npm run build)

python -m src.api.run --dev                          # http://localhost:3000
```

> 未构建前端时 /static-vue 不会挂载，CSS/JS 请求回落到 HTML，页面无样式。

**macOS / Linux 注意事项**

网络受限时走镜像：

```bash
# PyPI 阿里云镜像
pip install -r requirements.txt -i https://mirrors.aliyun.com/pypi/simple/
# 永久配置：
pip config set global.index-url https://mirrors.aliyun.com/pypi/simple/
```

`git fetch` 偶发 HTTP/2 帧错误或连接超时属网络抖动，拉取路径已做最多 3 次退避重试；仍失败可降级 HTTP/1.1 或走镜像：

```bash
git config --global http.version HTTP/1.1
git config --global url."https://<你的镜像>/https://github.com/".insteadOf "https://github.com/"
```

本机没有 Python ≥ 3.10 时，脚本会自动切换到 PATH 里可用的新版解释器（`python3.11` / `python3.12` 等）；仍然找不到时会打印用 uv 装解释器的命令 —— 无需 root，也不动系统 Python。

## Docker（可选 · 四进程 compose 布局）

用 `python quickstart.py --docker` 可让脚本自动生成 `JWT_SECRET` 并起容器（脚本会自动定位 `deploy/docker-compose.yml`）。

```bash
export JWT_SECRET=$(openssl rand -hex 32)
# deploy/docker-compose.yml 声明了 ${JWT_SECRET:?JWT_SECRET required}，缺失时容器会立刻退出
docker compose -f deploy/docker-compose.yml up -d
```

**Docker 注意事项**

- 编排与镜像都在 `deploy/` 下：`deploy/docker-compose.yml`（grape-server / event-server / worker-server / insight-server 四进程 + nginx）、`deploy/Dockerfile`
- `JWT_SECRET` 缺失时容器立刻退出；本地试用也要先 export。`JWT_SECRET` 生成一次后固定保存，重启/重部署复用同一值（重新生成会让所有会话失效）
- 仓库根目录的 `.env`（模板 `.env.docker.example`）由 compose 的 `env_file` 整份注入容器：`ADMIN_JWT_SECRET` / `GRAPE_LLM_TOKEN_SECRET` 是**可选**兼容回退（单密钥、无 kid 轮换；首次上线直接用池时可省略），首选轮换池配在 `configs/security.json` 的 `admin_jwt` / `llm_broker`；`GRAPE_HOST_ENV`、`DEVOPS_DB_*` 等也写在这里
- 生产环境还要配 `configs/security.json` 的 `admin_jwt` / `llm_broker` 轮换池与 `credential_keys`（或 env 兼容回退），见下文「生产与安全配置」
- 入口是 nginx（80）：WebUI 与 API 都在 `http://<主机>/`；自检 `curl -fsS http://127.0.0.1/api/health`
- 四进程端口：38080（Mgmt / 用户面 API · IM WS · 前端托管）、38081（Event / webhook · A2A）、38082（Worker / runtime 协议 · tasks · chat）、38083（Insight / 可观测与仪表盘）

## 生产与安全配置

自建/生产部署在上线前要配好三组密钥，它们都要求与 `JWT_SECRET` **相互独立**，不能复用同一串。
管理端与 LLM broker 密钥优先用 `configs/security.json` 的**轮换池**（与用户面 `jwt` 池同模式：`secret_keys` +
`kid_current`，支持平滑轮换）；环境变量 `ADMIN_JWT_SECRET` / `GRAPE_LLM_TOKEN_SECRET` 是**可选兼容回退**
（单密钥、无 kid 轮换）：**首次上线直接用池时可省略**；`ADMIN_JWT_SECRET` 仅已部署过 env-only 中间版本的
环境需要（验无 kid 旧 token），`GRAPE_LLM_TOKEN_SECRET` 仅分支前已在用 env、需兼容在途旧票时短暂使用
（或把旧 secret 作为旧 kid 纳入池）。

### 1. 先确认生产判据会命中

满足任一条件即按生产处理：

- `configs/security.json` 的 `"env": "production"`（只认字面 `production`）；
- 环境变量 `GRAPE_HOST_ENV=production`（或 `prod`）；
- 目标库名 / DSN / 主机含 `prod` 段（如 `DEVOPS_DB_NAME=<domain>_prod_db`），或 `configs/db-backend.json` 的 `mysql.host` / `mysql.database` 含 prod 段。

判据是叠加的：`env=development` 但连着生产库的机器同样按生产处理。

### 2. 必配项

| 配置 | 位置 | 要求 |
| --- | --- | --- |
| `jwt.secret_keys` + `jwt.kid_current` | `configs/security.json` | **生产判据下必填**（用户面签名密钥轮换池）：`kid:secret,...`，每个 secret ≥32 字符、`kid_current` 必须在池内，且不能只写 `kid_current` 无池。**池配置非法时 mgmt 在任意环境启动门禁拒绝、用户 token 签发 fail-closed**（不回退 `JWT_SECRET`/随机）；**生产判据 = `env=production` 或 DB/主机 prod 标记**，命中且无池时强 `JWT_SECRET` 也不能签发（生产启动门禁要求配池）；非生产无池才保留 env/开发回退。池内 <32 的 kid 验签直接拒绝；无 `kid` 旧 token 保留 env 回退（生产下不能据此签发）。详见 [docs/security/admin-auth-and-xff-hardening.md](docs/security/admin-auth-and-xff-hardening.md) §1.4 |
| `admin_jwt.secret_keys` + `admin_jwt.kid_current` | `configs/security.json` | **首选**（管理端 token 独立签名密钥轮换池）：`secret_keys` 格式 `kid:secret,...`；每个 secret ≥32 字符，不得等于 `JWT_SECRET` 或 `jwt.secret_keys` 任一 secret；`secret_keys` 非空时 `kid_current` 必须在池内。签发 token 带 `kid`，验签按 `kid` 只查该池，可平滑轮换 |
| `ADMIN_JWT_SECRET` | 进程环境变量（`.env` / systemd env / compose env） | **可选兼容回退**（单密钥、无 kid 轮换）：`admin_jwt` 未配时生效，≥32 字符且不得复用 `JWT_SECRET` / `jwt.secret_keys`。**首次上线直接用 `admin_jwt` 池时可省略**；仅已部署过 env-only 中间版本（或测试/开发）时用于验无 kid 旧 token / 旧 refresh。池已配置时只要 env 设置了，仍会通过启动门禁的弱/复用校验 |
| `credential_keys` | `configs/security.json` | 生产判据下必填，格式 `kid:base64-32B`（多个用逗号分隔；生产判据下首个独立 kid 用于签发）。kid 先去空白且仅允许字母/数字/_ . -；密钥必须合法 base64 且 32 字节。密钥材料必须随机生成：独立 kid 不得复用 `JWT_SECRET` 原文/base64/sha256/HKDF、`jwt.secret_keys` 原文/base64/sha256/HKDF，也不得等于内置 dev 公钥 `b"0"*32`（运行时与 011 同样拒绝；未经 mgmt 启动门禁的 worker/runtime 也拒绝签发）。空/非法 kid、坏 base64/长度 → 启动门禁/运行时签发整环拒绝，读侧/audit 保留有效项 |
| `credential_kdf_salt` | `configs/security.json` | 可选；只影响非生产派生路径。写出第一个 `hkdf2-` 信封后不可再改 |
| `llm_broker.secret_keys` + `llm_broker.kid_current` | `configs/security.json` | **首选**（启用 LLM broker 时）：票据 HMAC 密钥轮换池，格式/约束同 `admin_jwt`；`tkh1` 票据格式不变（无 kid），验签依次尝试池内全部密钥；所有签发/验签进程（含 external 数据面）必须看到同一密钥集合 |
| `GRAPE_LLM_TOKEN_SECRET` | 进程环境变量 | **可选兼容回退**（单密钥、无 kid 轮换）：`llm_broker` 未配时生效，≥32 字符且不得复用 `JWT_SECRET` / `jwt.secret_keys`。**首次上线直接用池时可省略**；仅分支前已在用该 env、需兼容在途旧票时短暂使用（或把旧 secret 作为旧 kid 纳入池，旧票 TTL ≤ `RUNTIME_TASK_TIMEOUT+300s`）。四进程布局下签发/验签进程是 `grape-worker-server`，单进程是 `main:app`；远程 worker 不需要 |
| `key_rotation`（`enabled`/`mode`/`propagation_seconds`/周期/宽限） | `configs/security.json` | **可选**自动轮换策略（默认全关、`mode=""`）：需 `enabled=true` + **显式 `mode`** + 域 `enabled=true` + 域已配 config 池才自动轮换；`single_host` 单机原子，`shared` 多实例（DB leader + 两阶段，`propagation_seconds` 默认 5，leader TTL 按启用域数放大）；多主须 `shared` 且所有签发/验签方共享同一份 `security.json`（同一 realpath/挂载），否则保持关闭；首轮只写基线、到期轮换；宽限默认 30 天（`jwt`/`admin_jwt`）/按票 TTL+余量推导（`llm_broker`，默认 70 分钟；显式小于票 TTL 拒绝轮换）；`credential_keys` 不自动轮换。详见 [docs/security/key-rotation.md](docs/security/key-rotation.md) |
| `GRAPE_FORBID_DERIVED_CREDENTIAL_READ` | 进程环境变量 | **可选**，默认关；`1/true/yes/on` 开启后环外不再按 `JWT_SECRET` 派生回落（历史派生信封解不开→`UnknownKeyError`/凭据缺失）；**必须等 011 清零+未登记扫描通过后，逐台 canary 开启并重启**；取消 env 重启即回滚。详见 [docs/security/credential-key-separation.md](docs/security/credential-key-separation.md) §2.1 |

`configs/security.json` 可从仓库的 `configs/security.example.json` 复制后填写。`jwt` / `admin_jwt` / `llm_broker` 池与 `key_rotation` 策略约 1s 内热加载（无需重启）；`credential_keys`、env 变量与启动门禁仍需重启（见 §4）。**last-known-good**：已成功加载过配置后，`security.json` 读取/解析失败、文件缺失、顶层非对象或已知字段类型错误会保留上次成功配置并告警，不清空、不降级生产判据；首次启动无 last-good 时缺失按空配置、坏 JSON 返回空并重试——**生产判据不要只依赖 `security.json` 的 `env=production`**，请同时设置 `GRAPE_HOST_ENV=production` 和/或 prod DB/DSN 标记兜底。

生成示例：

```bash
# JWT_SECRET / ADMIN_JWT_SECRET / GRAPE_LLM_TOKEN_SECRET：各自独立随机串
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
# credential_keys：随机 32 字节
python3 -c "import base64,secrets; print('ck1:'+base64.b64encode(secrets.token_bytes(32)).decode())"
```

### 3. Docker 部署的变量落点

- 仓库根目录 `.env`（模板 `.env.docker.example`）由 `deploy/docker-compose.yml` 的 `env_file` 注入全部容器：写 `ADMIN_JWT_SECRET` / `GRAPE_LLM_TOKEN_SECRET`（**可选**兼容回退；首次上线直接用池可省略）、`GRAPE_HOST_ENV`、`DEVOPS_DB_*` 等；
- `JWT_SECRET`：手工 `docker compose -f deploy/docker-compose.yml up -d` 时按上面 Docker 小节 `export`（compose 用 `${JWT_SECRET:?...}` 做必填插值；只写仓库根 `.env` 不满足该插值）；用 `python quickstart.py --docker` 时脚本会自动生成并以 `--env-file .env` 读取仓库根 `.env`，无需手工 export；
- `jwt` / `admin_jwt` / `llm_broker` 轮换池、`key_rotation` 策略、`credential_keys` / `credential_kdf_salt`、`env=production` 都写在宿主机 `configs/security.json`（`configs/` 已挂载进容器）；**池与 `key_rotation` 策略约 1s 内热加载**（容器读同一挂载文件），`credential_keys`、env 与启动门禁仍需重启相关容器。自动轮换由 mgmt 容器（`grape-server`）内置调度器执行（默认关；需显式 `mode`；多主/多实例必须 `shared` 且所有容器挂载同一份 `configs/security.json` 同一 realpath，leader 依赖同一 DB；否则保持关闭；见 §6 与 [docs/security/key-rotation.md](docs/security/key-rotation.md)）。011 迁移/派生读开关见 §5 与 [docs/security/credential-key-separation.md](docs/security/credential-key-separation.md)。

### 4. 启动门禁与失败时机

- 只有 mgmt 进程（单进程 `src/api/main.py` / 四进程 `src/api/grape_server.py`）在启动时做安全门禁：生产判据下会聚合校验并在失败时退出：
  - **用户 JWT 池**（`jwt.secret_keys` / `kid_current`）：与 `admin_jwt` 同口径校验（池语法、`kid_current` 命中、每个 secret ≥32、只有 `kid_current` 无池也非法）；**任何环境**发现池配置错误都拒绝启动并输出 `JWT 密钥池配置错误：...`。**生产判据 = `is_production()` 或 DB/主机 prod 标记**（`GRAPE_HOST_ENV`/DSN/库名/主机）：命中且**无池** → 禁止签发、生产启动门禁要求配池（强 `JWT_SECRET` 也不放行）；非生产无池才保留 env/开发回退。池内 <32 的 kid 验签直接拒绝；≥32 旧 kid 可验；无 `kid` 旧 token 保留 env 回退（生产下不能据此签发）。池非法时用户 token 签发 fail-closed（`RuntimeError`，不回退 `JWT_SECRET`/随机）。
  - **管理端签名密钥**（`admin_jwt_startup_error`，运行时复用 `admin_jwt_config_error`）：`admin_jwt.secret_keys` 非空时要求格式合法、`kid_current` 在池内、每个 secret ≥32 且不复用 `JWT_SECRET` / `jwt.secret_keys`；env `ADMIN_JWT_SECRET` 即使池已配置，设置了也做 ≥32 / 不复用校验；池与 env 都未配置时才报错要求生产显式配置（首选轮换池）。**生产判据下签发/验签/热加载同样校验**：热改池为复用材料（如 `a1:<JWT_SECRET>`）后签发抛错、旧/伪造 admin token 验签拒绝；开发态无池无 env 的 dev 域分离兼容保留。
  - **凭据加密密钥**（`credential_keys_startup_error`）：环内至少一个独立 kid；kid 先去空白且仅允许 `[A-Za-z0-9_.-]`（空/非法 kid、坏 base64/长度 → 整环拒绝签发）；独立 kid 材料不得复用 `JWT_SECRET`/`jwt.secret_keys` 的原文/base64/sha256/HKDF，也不得等于内置 dev 公钥 `b"0"*32`；应急开关按环内实际家族严格匹配。**运行时（含未经启动门禁的 worker/runtime）同样拒绝复用/dev 公钥/非法环签发**（`KeyringConfigError`），读侧保留有效项。
  - `startup_audit` 另对密钥环与盐指纹告警（不阻断）。
  - **LLM broker 票据密钥不在启动门禁内**：首次签发/校验票据时校验（生产判据下缺/弱/复用拒绝）；external 数据面进程（`scripts/grape-broker-run.py`）启动时校验「config 池语法 + `kid_current` 在池内」或「env 非空」二选一，两者都空直接失败。
  - 配置生效：`jwt` / `admin_jwt` / `llm_broker` 池、`key_rotation` 策略与 `env` 字段约 1s 内热加载；**`credential_keys` 受 `credential_crypto` latch 约束，首次配置/变更需重启**（且属数据重封场景）；`JWT_SECRET` / `ADMIN_JWT_SECRET` / `GRAPE_LLM_TOKEN_SECRET` / `GRAPE_FORBID_DERIVED_CREDENTIAL_READ` 等 env 变更需重启。**last-known-good**：已成功加载过配置后，文件缺失/读取或解析失败/顶层非对象/已知字段类型错误 → 保留旧配置并告警（不清空、不降级生产判据）；`reload()`/`reload_if_changed()` 只有成功才替换，文件恢复后自动重读；**首次启动无 last-good** 时缺失按空配置、坏 JSON 返回空并重试，故生产判据要同时设 `GRAPE_HOST_ENV`/DB prod 标记兜底。**启动门禁 / `startup_audit` 只在启动时执行**（热改坏配置不会重跑门禁，但用户 JWT 池/管理端池/凭据签发在运行路径已 fail-closed；确认生产配置后应重启复验）。详见 [docs/security/key-rotation.md](docs/security/key-rotation.md) §6。
- runtime（`grape_worker_server.py`）、event（`grape_event_server.py`）、insight（`grape_insight_server.py`）不跑该门禁：缺 `credential_keys` 会在首次读写任务快照时失败（runtime 的 `/env`/claim 与任务写入、event 入队加密；insight 不读写快照）；`jwt` 池非法会在首次签发/验签时 fail-closed。发布前请逐进程核对 `configs/security.json` 与 env 一致（`jwt`/`admin_jwt`/`llm_broker` 池、`key_rotation`、`credential_keys`、`credential_kdf_salt`、运行态/`pending`；共用的 `JWT_SECRET` 等），不能只看 mgmt 是否启动成功。完整清单见 [docs/security/credential-key-separation.md](docs/security/credential-key-separation.md) §3.5 与 [docs/security/key-rotation.md](docs/security/key-rotation.md) §9。
- 执行任务的 worker（新 worker + 新服务端）不需要 `credential_keys`；仍走旧服务端/旧 worker 回退路径（需要本地解密密文快照）的机型需要与服务端同一份密钥环。

### 5. 升级与迁移顺序（不能反）

1. **先配密钥**：`configs/security.json` 写入 `env=production`、独立 `credential_keys`（回滚窗口内把历史 kid 也留在环里；独立 kid 的 kid 须符合 `[A-Za-z0-9_.-]+`、密钥为随机 32 字节 base64，不得复用 `JWT_SECRET`/`jwt.secret_keys` 材料或等于 dev 公钥 `b"0"*32`）、用户 `jwt` 轮换池（生产判据必填；非法时任何环境启动失败/签发 fail-closed；生产判据含 DB/主机 prod 标记，命中且无池禁止签发）、管理端 `admin_jwt` 轮换池；启用 LLM broker 时写 `llm_broker` 轮换池。**首次上线直接用池即可，无需 `ADMIN_JWT_SECRET` env**；仅已部署过 env-only 中间版本、或分支前已在用 `GRAPE_LLM_TOKEN_SECRET` 且要兼容在途旧票时，按 §6 处理（把旧 env secret 作为旧 kid 纳入池 / 短暂保留 env）。`JWT_SECRET` 仍要保留（历史无 `kid` token、011 解旧信封、回滚窗口）。同时配置 `GRAPE_HOST_ENV=production`（和/或 prod DB/DSN 标记）作为生产判据兜底，不能只靠 `security.json env=production`。
2. **再升级代码**并重启所有进程（含 worker 机型）。此后生产不再由 `JWT_SECRET` 派生凭据密钥；`GRAPE_FORBID_DERIVED_CREDENTIAL_READ` 此时保持关闭（默认关，保留迁移/回滚兼容）。日后的池/`key_rotation` 策略变更可热加载，`credential_keys` 与 env 变更仍需重启。自动轮换可按 §6 开启（默认关；须显式 `mode`）。
3. **停写并跑迁移 011**（每个域库先 dry-run，再 `--apply`）：`scripts/migrations/011_rewrap_derived_credential_envelopes.py`。**apply 期间必须停写**（至少停掉会落凭据信封的进程）；默认会跑未登记表列扫描：命中未登记疑似信封会打印 `table.column=count` 并 exit 2（先补 `MANIFEST`/排查清理；确认接受才加 `--accept-unlisted`，结论仅限 MANIFEST 范围；`--no-scan-unlisted` 明确「未登记扫描已跳过，覆盖未证明」、**不再打印「自检通过」**）。运行环境需要历史 `JWT_SECRET` 才能解旧信封；目标签发 kid 必须真正独立（复用 `JWT_SECRET`/`jwt.secret_keys` 材料、等于 dev 公钥、kid 非法 → 拒绝并 exit 2，校验通过前不打印「（独立密钥）」）；DB 连接/拓扑/计划/备份/改写/复核异常统一 exit 2（备份/改写异常提示部分数据可能已提交，停写复核后重跑）。exit 0 且复核到 0 残留、未登记扫描通过才算覆盖自证通过；`--apply` 返回 1 表示仍有可迁移残留（并发写入？需重跑），返回 3 表示仍有不可解残留（需按文档处置；`--accept-undecodable` 的 0 只表示运维接受残留）。
4. **校验与覆盖自证**：`/api/admin/bot-token-health` 与仓库列表抽查；再跑一次 011 dry-run，要求 MANIFEST 0 命中**且未登记扫描 0 命中**（或命中已登记/解释并如实记录范围）；确认无并发新增。之后才可认定存量与 `JWT_SECRET` 脱钩。使用 `--no-scan-unlisted`/`--accept-unlisted` 时只能按对应边界记录，不能声称完全脱钩。
5. **逐台 canary 开启派生读开关**（`GRAPE_FORBID_DERIVED_CREDENTIAL_READ=1`）：先一台/一个实例设置 env 并重启，验证凭据解密、`/env`、claim、OAuth 等关键路径无 `UnknownKeyError`/凭据缺失，再全量；任何失败取消 env 并重启回滚。011 未清零就开启会让环外历史派生信封直接不可解（`dev` 环外本就需环内条目/011 重封）。
6. **最后轮换 `JWT_SECRET`**（会使全部登录会话失效，低峰期做）。**必须在迁移复核 0 残留、未登记扫描通过且派生读开关完成 canary/全量验证（第 3–5 步）之后**；轮换收尾前轮换会让旧 `derived*` 信封永久不可解。

**上线前待完成证据项（arch 审查 B-01/B-02/C-05；未关闭，不要声称已通过）**：

* **B-01（011 回滚演练 + 生产规模测量）**：备份表 + 手工反向 UPDATE 已具备，但**无回滚演练记录、无 `--rollback` 脚本/自动化回滚用例，也无生产/等规模 dry-run 的行数、耗时、锁等待/延迟、备份表体积测量**；上线前必须在目标 MySQL/SQLite 副本补做「apply → 备份表反向 → 旧代码/旧 key 读取 → 再 apply」并留档。
* **B-02（轮换可观测性）**：轮换组件目前只有 Logs（WARN/INFO）与手动 `--status`；**无 Metrics/Traces/告警规则/feature 级 Profile**，阈值未定；上线前补齐并验证，否则不要声称已监控。
* **C-05（shared 真实 DB leader/共享盘/多实例演练）**：真实 DB leader 竞争/释放/过期、共享盘 rename/fsync、多实例并发、NTP、崩溃恢复与 CLI `ensure_bound` 尚未在目标环境演练并留档；**完成前生产不得开启 `shared`**。
* 上述证据项与启动门禁范围、逐进程核对清单详见 [docs/security/key-rotation.md](docs/security/key-rotation.md) §9 与 [docs/security/credential-key-separation.md](docs/security/credential-key-separation.md) §4。

### 6. 管理端与 LLM broker 密钥轮换（自动 + 手动）

两者与用户面 `jwt` 池同模式，且三域（`jwt` / `admin_jwt` / `llm_broker`）都支持**内置自动轮换**：轮换期间**旧 key 留在池内**，新票/新 token 只用 `kid_current` 对应 key 签发；`configs/security.json` 的池与 `key_rotation` 策略约 1s 内热加载（无需重启）；环境变量变更仍需重启；`credential_keys` 不参与自动轮换（需重启 + 011 类重封）。设计、字段与限制见 [docs/security/key-rotation.md](docs/security/key-rotation.md)。

**首次上线直接配池即可，env 可省略**。下文手动轮换的管理端第 4 步与 broker「首次从 env 切到池」只针对两类历史场景，不是通用迁移窗口：管理端——已部署过 env-only 中间版本；LLM broker——分支前已在用 `GRAPE_LLM_TOKEN_SECRET` 且有在途旧票。

#### 6.1 自动轮换（可选，默认关闭；必须显式声明 `mode`）

在 `configs/security.json` 增加/启用 `key_rotation`（示例；默认值见 `configs/security.example.json`）：

```json
"key_rotation": {
  "enabled": true,
  "mode": "single_host",
  "propagation_seconds": 5,
  "check_interval_minutes": 60,
  "domains": {
    "jwt":        { "enabled": true, "interval_days": 30, "grace_days": 30 },
    "admin_jwt":  { "enabled": true, "interval_days": 30, "grace_days": 30 },
    "llm_broker": { "enabled": true, "interval_days": 30, "grace_minutes": 70 }
  }
}
```

- **自动轮换条件**：`key_rotation.enabled=true` + **`mode` 显式且合法**（`single_host` / `shared`）+ 该域 `enabled=true` + 该域已配 config 池。`enabled=false` 全部跳过；`enabled=true` 但 `mode` 未声明/非法时自动不执行：`--run-due` 报错退出 1，调度器告警且不写配置；手动 `--rotate`/`--prune` 在 mode 非法时报错，未声明 mode 时按单机原子执行。
- **`mode` 拓扑**：
  * `single_host`：单机/单写者/单 mgmt；本机文件锁 + 一次原子写；**不等待传播**。默认 systemd 单元 `--workers 2` 会起两个 mgmt worker（各跑调度器），文件锁能串行写但新 kid 在另一 worker 热加载前（≤约 1s）可能短时验签失败；选 `single_host` 请设单 worker，或改用 `shared` 并让 `propagation_seconds` 覆盖热加载。
  * `shared`：多实例/多主共享同一份 `security.json`；先抢 DB 分布式锁（`src/kernel/lock.py`，key=`security-rotation:<配置 realpath 的 sha256>`，TTL=`max(120, int(propagation_seconds × 启用域数)+60)`，按启用域数放大以覆盖多域串行等待），抢不到/DB 锁异常 **fail-safe 跳过（只告警、不写、不回退单机）**；**独立 CLI 的 shared 非 dry-run 操作需先 `contracts_wiring.ensure_bound()` 绑定 kernel ports**，绑定失败/端口未绑定退出 1（不当作 leader busy）；`--status`/`--dry-run`/无待办 no-op（如 `--prune` 无到期 key）不绑定不抢锁。两阶段：stage 追加新 kid/secret + `pending_kid`/`pending_since`/`pending_old_kid`（不动 `kid_current`/`last_rotated_at`/`retire_after`、不 prune）→ 释放文件锁但持 leader 等 `propagation_seconds` → finalize 校验 pending 后切 current、记旧 current `retire_after=max(旧值, finalize_at+grace)`、写 `last_rotated_at`、清 pending、prune。
  * **多主（现网多 mgmt）必须 `mode=shared` 且所有签发/验签方（含 external/Rust 数据面）共享同一份 `security.json`（同一 realpath/挂载）；仅 `mode` 不解决配置分发**；做不到就保持自动轮换关闭。各实例 `mode` 必须一致；不同路径会得到不同 leader 锁 key（等于各抢各的锁）；多域串行等待总时长≈启用域数×`propagation_seconds`，leader TTL 已按启用域数放大；仍应让 `propagation_seconds` 贴近真实传播时间。真实 DB leader/共享盘/多实例演练（C-05）未完成前，生产不得开启 `shared`（见上文证据项）。
  * **崩溃恢复**：pending 到期后下次运行直接 finalize；未到期跳过；pending 不完整/`pending_kid` 不在池/`kid_current` 被改 → 清 pending 并报错不切换，同时**清理孤儿 staged key**（`pending_kid` 与本次 `expected_kid` 中非 current 且在池内者及其 `retire_after`；保留 current；无法识别不猜测）；**不要在 pending 未收口时切 mode、删 pending 或整份覆盖配置**（重部署覆盖会丢 pending/last/retire）。
  * 共享盘 `rename`/`fsync` 语义需验证；各机 NTP 对时。
  * **锁内 mode/enabled 竞态**：锁内重读发现 `mode` 变为 shared/非法/其它值，或自动轮换时 `enabled` 变化 → 中止、报错「请重试」、不写配置；shared 的 stage 前/finalize 前同样校验。
- 调度由 mgmt 进程内置（单进程 `src/api/main.py` 或四进程 `src/api/grape_server.py` 的 lifespan 启动线程，shutdown 停止），**无需外部 cron / systemd timer**；worker/event/insight 不跑调度。启动后先跑一轮检查，之后按 `check_interval_minutes`（默认 60 分钟）周期检查；修改策略热加载后调度器下一轮生效（最长等一个周期）。
- 首轮无 `last_rotated_at` 只写基线（不立即换钥）；到期后生成新 kid/secret、旧 current 按 `grace_*` 保留（记 `retire_after`）、`last_rotated_at` 写轮换/finalize 时间；`prune` 只删到期且非 current 的 key（current 永不删；无 `retire_after` 的旧 key 不会自动删）。
- `llm_broker` 的 `grace_minutes` 必须 ≥ 最大票 TTL（`RUNTIME_TASK_TIMEOUT + 300s`；省略时默认由票 TTL + 300s 余量推导，默认 **70 分钟**；显式小于票 TTL 时该域轮换被拒绝并报 `grace_ttl_error`，`--status` 同时给 `warnings`）；`jwt`/`admin_jwt` 默认 `grace_days=30` 覆盖 refresh（滚动 7 天 / 绝对上限 30 天）。
- 状态与手动干预：

```bash
python scripts/rotate_security_keys.py --status [--json]                # 展示 mode/armed/pending/leader_lock
python scripts/rotate_security_keys.py --run-due [--dry-run]            # 按开关/到期规则；enabled=true 且 mode 未声明/非法退出 1
python scripts/rotate_security_keys.py --rotate admin_jwt [--dry-run]   # 手动轮换：single_host 不自动 prune；shared 走 leader+两阶段（finalize 会 prune）
python scripts/rotate_security_keys.py --prune jwt [--dry-run]          # 清理已过宽限且非 current 的 key；shared 需 leader
# 可选：--now <ISO UTC|epoch>（演练/对账）、--config <security.json 路径>（临时/离线）
```

  退出码：`0` 成功（含 no-op / **leader 忙或 DB 锁异常 fail-safe 跳过** / dry-run）；`1` 轮换、配置、依赖或写入错误（含 `--run-due` 在 `enabled=true` 且 mode 未声明/非法、`--rotate`/`--prune` mode 非法、目标域未配池、**通配 `--rotate` 全部域无池/`security.json` 缺失**、pending 非法、**shared CLI 绑定 kernel ports 失败/PortNotBound**、文件锁获取失败、属主无法保留、锁内 mode 变化）；`2` 参数错误（含**未知域**）。`--status` 只读、不触 DB/leader、不绑定 ports、且不输出 secret（打印 `warnings`）；`--dry-run` 不写配置/备份、不加锁、不绑定 ports、不等待（shared 也不 sleep）；`--run-due` 在 `enabled=false` 时跳过并退出 0；shared `--prune` 无到期 key 时不绑 ports、不抢 leader、不建锁文件。`--rotate` 会把 `last_rotated_at` 重置为本次轮换/finalize 时间。
  依赖：shared 的非 dry-run 操作需要可加载 `src.api.contracts_wiring` 与 DB 驱动、目标 DB 已初始化分布式锁、共享配置可读；`ensure_bound()` 失败或 acquire 抛 `PortNotBound` → 明确错误并退出 1，不会静默当作 leader 不可用。leader 锁 TTL 按启用域数放大，覆盖多域串行等待。
  写入/锁/权限：轮换写入会留备份 `configs/security.json.bak-key-rotation`（最近一次，0600）与锁 `configs/security.json.rotation.lock`；**POSIX 下打开锁文件或 flock 失败即 fail-closed（拒绝无锁写入）**，只有无 fcntl 平台（Windows）才回退进程内锁并告警。**原子写保留目标 `security.json` 原 uid/gid**（root 跑 CLI 不改属主；无法 chown 时拒绝替换；Windows/文件系统不支持 chown 才跳过并告警；NFS root-squash/无法 chown 先确认或改用同 UID 账号运行 CLI）；已有备份保留属主、新建备份按运行用户创建，建议以服务 UID 运行 CLI。shared 两阶段各写一次，最终备份是 stage 后/finalize 前的状态（含 pending），回滚前注意；备份含旧 secret，注意保护。`--config` 用于临时/离线文件，写后 `reload()` 重载的是默认 `configs/security.json`（不会自动切换运行进程的配置路径），leader 锁也按该路径 realpath 计算。

#### 6.2 手动轮换步骤（`--rotate` 或直接编辑 `security.json`）

手动编辑 `configs/security.json` 时，池/`key_rotation` 变更约 1s 内热加载（无需重启）；多机需自行同步同一份配置（`mode=shared` 的多主必须同一 realpath/内容）。更推荐用 `--rotate`：`single_host`/`mode=""` 为单机原子（不自动 prune；`single_host` 不等待传播，默认 systemd `--workers 2` 时请先设单 worker 或改 shared）；`mode=shared` 会先校验目标池、绑定 kernel ports、抢 DB leader 并走两阶段（stage→等 `propagation_seconds`→finalize，finalize 内 prune），leader 忙/DB 锁异常则 fail-safe 跳过（退出 0），端口装配失败则明确退出 1。已有 pending 时：到期则 finalize，未到期返回 pending，不会另起轮换；pending 非法/丢失时清 pending 并清理孤儿 staged key（非 current），报错不切换。不要在 pending 期间切 mode/删字段。多主未共享同一份配置、未完成 C-05 演练或 `--config` 用离线路径时，不要据此操作生产轮换。

**管理端（`admin_jwt`）**：

1. 新 kid:secret 加入 `admin_jwt.secret_keys`（保留旧 kid），保存后约 1s 内热加载（或重启）；此时旧 token 仍可验。
2. 把 `admin_jwt.kid_current` 切到新 kid；此后新签发的 access/refresh token 带新 `kid`。
3. 旧 access 15 分钟过期；旧 refresh 滚动 7 天（绝对上限 30 天）。旧 kid 保留到旧 token 过期后移除；
   带已移除 `kid` 的 token 一律 401。
4. **仅 env-only 中间版本环境**（老 token 是无 kid 的 `ADMIN_JWT_SECRET` 签名 token）：先配好
   `admin_jwt` 池，短暂保留 env 可继续验旧 access/refresh；旧 refresh 使用后换发带 kid 的新 token
   （7 天滚动、绝对上限 30 天）；旧 token 过期或撤 env 后需重登。**首次上线直接用池即可，无需 env**：
   本分支之前 admin token 用用户 JWT 密钥签名，升级后本来全部失效、需重登。

**LLM broker（`llm_broker`）**：

1. 新 kid:secret 加入**所有**签发/验签进程的 `llm_broker.secret_keys`（服务端/embedded、`llm_proxy` 所在
   进程、external 数据面、Rust 数据面），旧 kid 保留；所有进程必须看到同一密钥集合。
2. 把 `llm_broker.kid_current` 切到新 kid；此后新 `tkh1` / `ctr1` 票用新 key 签发（票面仍无 kid）。
3. 等最大票 TTL 过去：用户票 `RUNTIME_TASK_TIMEOUT + 300s`；控制面 `ctr1` 票 30s。旧 kid 在池内时旧票
   仍可验（验签 try-all）。
4. 移除旧 kid（如仍设置 env 旧密钥，此时一并撤掉）；旧票此后验签失败。

**首次从 env 切到池**（分支前已在用 `GRAPE_LLM_TOKEN_SECRET`、有在途旧票）：旧票 TTL ≤
`RUNTIME_TASK_TIMEOUT + 300s`（ctrl 票 30s），不是长期迁移窗口。任选其一：
①**推荐**把旧 env secret 作为旧 kid 加入 `llm_broker.secret_keys`（无需 env，等一个票 TTL 后移除旧 kid）；
②短暂保留 env 至旧票过期，再从所有进程撤掉；③接受至多一个 TTL 的旧票验签失败（任务侧按失败/重试处理）。
**首次上线**（无在途旧票）直接用池即可、env 可省略；只配 env 的部署无法平滑轮换（单密钥），建议迁到池。

细节见 [docs/security/key-rotation.md](docs/security/key-rotation.md)（自动/手动轮换、`mode`/leader/两阶段、热加载、CLI、多机注意）、[docs/security/credential-key-separation.md](docs/security/credential-key-separation.md)（凭据迁移/未登记扫描/派生读开关/回滚与 broker 失败路径）、[docs/security/admin-auth-and-xff-hardening.md](docs/security/admin-auth-and-xff-hardening.md)（管理端/用户 JWT 池严格校验与 step-up）与 [docs/design/llm-broker-random-token-spec.md](docs/design/llm-broker-random-token-spec.md)（`tkh1`/轮换契约）。

## 首次登录与零配置体验

本地启动**不需要任何 `configs/` 配置**，克隆下来直接启动即可，在 WebUI 用**用户名 + 密码注册登录**：

- 未配置邮箱服务时，注册自动跳过邮箱验证码（邮箱栏填占位地址即可，不做格式与真实性校验），注册成功即已登录
- 未配置 GitCode / GitHub OAuth 时，登录页提示"请使用用户名密码注册登录"，第三方登录按钮置灰，本地账号照常可用
- 项目模板无需手工准备：`examples/` 克隆下来只有一份 README，**首次启动自动从 [grape-template](https://github.com/grape-dev/grape-template) 拉取模板库**（启动日志 `Templates: ... verified OK` 即同步完成）

## 其余配置与上线部署

| 事项 | 位置 |
| --- | --- |
| 执行引擎与模型配置（运行前提） | [docs/CONFIGURATION.zh.md](docs/CONFIGURATION.zh.md) |
| 平台对外配置（对外基址 / OAuth / 机器人凭据） | [docs/CONFIGURATION.zh.md](docs/CONFIGURATION.zh.md) |
| 上线部署（启动方式 / 数据库 / 配置清单） | [docs/DEPLOYMENT.zh.md](docs/DEPLOYMENT.zh.md) |
| 生产与安全配置（密钥 / 轮换 / 热加载 / 迁移 011 / 派生读开关 / 启动门禁 / 回滚） | 本文件「生产与安全配置」 · [docs/security/key-rotation.md](docs/security/key-rotation.md) · [docs/security/credential-key-separation.md](docs/security/credential-key-separation.md) · [docs/security/admin-auth-and-xff-hardening.md](docs/security/admin-auth-and-xff-hardening.md) · [docs/design/llm-broker-random-token-spec.md](docs/design/llm-broker-random-token-spec.md) |

## 更新与维护

```bash
cd grape
git pull --ff-only                  # 拉取最新代码
pip install -r requirements.txt     # 依赖有变化时重装
```

**国内网络**：源码改用 GitCode 镜像 `git clone https://gitcode.com/grape-dev/grape.git`；pip 依赖加国内镜像源。

## 卸载与本地数据清理

卸载分两档：**保留数据卸载**只移除程序，重装后账号、配置与业务数据仍在；**彻底清理**连同本地数据一起删除，**不可恢复**——执行前先备份 `data/`。

### 停止服务

| 安装方式 | 停止 |
| --- | --- |
| 脚本 / 源码（`git clone` 后 `python3 quickstart.py` 或 `python -m src.api.run`） | 前台启动按 `Ctrl-C`；后台启动用启动时打印的 pid：`kill <pid>`（Windows：`taskkill /PID <pid> /F`） |
| Docker | `docker compose -f deploy/docker-compose.yml down` |

pid 遗失时按端口定位（本机）：`ss -tlnp | grep -E ':3000|:8080'`，结束对应的 pid。开发形态 `python -m src.api.run --dev` 只监听 3000；生产形态 `python -m src.api.run` 监听 3000 与 8080；Docker 入口 nginx 监听 80，四进程监听 38080–38083。

### 卸载程序

| 安装方式 | 卸载 |
| --- | --- |
| 脚本 / 源码 | **保留数据卸载**：先把 `data/`、`.env`、`configs/` 迁出克隆目录（如 `../grape-keep/`），再删除克隆目录；**彻底清理**：直接 `rm -rf grape`，见下文「彻底清理」。 |
| Docker | `docker compose -f deploy/docker-compose.yml down` 保留数据卷；加 `-v` 连数据卷一起删除 |

`rm -rf grape` 会连同 `.venv/`、前端构建产物 `src/api/frontend/static-dist/`，以及目录内的 `data/`、`.env`、`configs/` 一并删除，因此它只属于彻底清理；保留数据卸载必须先迁出数据。

### 本地数据与配置位置

| 对象 | 位置 | 说明 |
| --- | --- | --- |
| SQLite 库 | `data/sessions.db` | 账号、场景、Issue / PR 等业务数据（`DEVOPS_DB_PATH` 可改路径） |
| 数据库备份 | `data/backups/` | SQLite 迁移前的旧库备份（默认保留最近 5 份，`DB_BACKUP_KEEP` 可调） |
| 环境与密钥 | `.env` | `JWT_SECRET` 等密钥与运行配置 |
| 平台配置 | `configs/` | `login-whitelist.json`、`db-backend.json`、`server-config.json`、`oauth-providers.json` 等；`security.json`（JWT / 凭据密钥）、`email.json`、`platform-bots.json`、`runtime-config.json`、`admin.env`、`cubesandbox-config.json` 等为本机自建（被 `.gitignore` 忽略） |
| 后台日志 | `logs/start.log` | `quickstart.py` 后台启动的日志 |
| 前端产物 | `src/api/frontend/static-dist/` | `npm run build` 生成，重装后需重新构建 |
| Docker 数据卷 | `grape-data` | 挂载到容器 `/app/data`，SQLite 库在该卷内 |
| Docker 审计卷 | `grape-audit` | 挂载到容器 `/var/log/grape`，沙箱审计 JSONL |

Docker 方式下 `configs/` 以目录挂载进容器，`.env` 由 compose 的 `env_file` 在容器**创建**时注入——`docker compose restart` 不会重读 `.env`，改动后需 `docker compose up -d` 重建容器；`data/` 落在数据卷里。注意 `JWT_SECRET` 不走 `env_file`，而由 compose 的 `${JWT_SECRET:?JWT_SECRET required}` 在 shell 插值中提供：手工 `docker compose up -d` 需先在 shell 里 export（或用 `python quickstart.py --docker`），只改仓库根 `.env` 不满足该插值，详见上文「生产与安全配置」§3。

### 保留数据卸载

停止并卸载程序（Docker 用 `down`，不加 `-v`），保留 `data/`、`.env`、`configs/`。脚本 / 源码形态的数据在克隆目录内，删目录前须按上文先把它们迁出克隆目录，重装后再放回。重装后旧账号、配置与数据仍在；`.env` 里的 `JWT_SECRET` 继续沿用，需要更换密钥时先停服务再改。

### 彻底清理

> ⚠️ **不可恢复**。先备份 `data/` 到克隆目录之外，避免后续 `rm -rf grape` 把备份一起删掉：
>
> ```bash
> cp -a data "../grape-data.bak-$(date +%Y%m%d)"
> ```
>
> Docker 形态的数据在卷里。`deploy/docker-compose.yml` 的 `grape-data` 卷没有声明 `name:`，Compose 会按项目目录（`deploy`）加前缀，实际卷名是 `deploy_grape-data`，裸名 `grape-data` 会挂到一个新建的空卷上导致备份为空。用项目内服务把卷数据流式打包到克隆目录之外（镜像需仍在，务必在 `down -v` 之前执行；`JWT_SECRET` 按上文先 export 或写进仓库根 `.env`）：
>
> ```bash
> docker compose -f deploy/docker-compose.yml --env-file .env run --rm --no-deps -T grape-server \
>   tar czf - -C /app data > "../grape-data.bak-$(date +%Y%m%d).tgz"
> ```
>
> 参照既有备份指引 [help/self-host/03-upgrade-backup.md](help/self-host/03-upgrade-backup.md)，由 Compose 解析真实卷名，避免挂错卷。

1. 按上文停止服务。
2. 删除本地数据、日志与密钥：

```bash
rm -rf data logs
rm -f .env
```

3. 删除你拷入 `configs/` 的本地配置（`.gitignore` 中列出的自建文件），随仓文件与 `*.example.json` 保留：

```bash
rm -rf configs/scenes
rm -f configs/platform-bots.json configs/global-bot-token.json \
      configs/login-whitelist.json configs/db-backend.json \
      configs/db-backend.json.* configs/server-config.json \
      configs/cubesandbox-config.json configs/runtime-config.json \
      configs/patrol-config.json configs/vlm-config.json \
      configs/grape-context.json configs/skill-description.json \
      configs/project-templates.json configs/admin.env \
      configs/scene-sync.json configs/email.json configs/crypto.json \
      configs/security.json configs/*.local.json configs/SETUP-GUIDE.md
```

`configs/security.json` 含生产 JWT / 凭据密钥，`configs/email.json`、`configs/platform-bots.json`、`configs/runtime-config.json`、`configs/admin.env`、`configs/cubesandbox-config.json` 等均为本机自建，须一并删除。也可用 `git clean -fdX configs/` 一次性删除 `configs/` 下所有被 `.gitignore` 忽略的本地配置（只删忽略文件，随仓文件保留）。

4. 删除程序：

```bash
rm -rf grape                                            # 脚本 / 源码
docker compose -f deploy/docker-compose.yml down -v     # Docker：连同 grape-data、grape-audit 卷
```

### 验证卸载

```bash
# 端口不再监听（按平台取一条，均无输出；正则带数字边界，避免 :80 命中 :8080/:8000）
ss -tlnp | grep -E ':(3000|8080|80|3808[0-3])([^0-9]|$)'                      # Linux
lsof -nP -iTCP -sTCP:LISTEN | grep -E ':(3000|8080|80|3808[0-3])([^0-9]|$)'   # macOS
netstat -ano | findstr /C:":3000 " /C:":8080 " /C:":80 " /C:":38080 " /C:":38081 " /C:":38082 " /C:":38083 "  # Windows

# 彻底清理后数据与配置已删除（均无输出）
ls data .env 2>/dev/null
ls configs/security.json configs/email.json 2>/dev/null

# Docker：无 grape 容器与数据卷（两条命令均无任何条目输出）
docker ps -a --filter name=grape --format '{{.Names}}'
docker volume ls --filter name=grape -q
```
