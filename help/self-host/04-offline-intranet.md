# 5. 离线与内网部署

> 面向**服务器不能访问互联网**的内网环境：镜像怎么进内网、构建依赖从哪来、装完怎么把 AI 模型指到内网端点。
> 联网环境按 [Docker 部署](./01-docker.md) 走即可，不需要看本文；本文只讲内网多出来的那几步。

## 5.1 先认清：这套部署在哪些时刻会联网

内网部署失败很少是「装不上」，而是漏了下面某一处出口。逐条对一遍再动手：

| 时刻 | 联网目的 | 出网对象 | 内网对策 |
|---|---|---|---|
| `docker compose up --build` | 拉基础镜像 `python:3.12-slim` / `nginx:1.27-alpine` / `grafana/alloy:v1.5.1` | Docker Registry | 走 5.2「外网构建后导入」，或把三个基础镜像导入内网私有 registry |
| 构建镜像过程中 | `apt-get update/install` 装 `gcc`/`g++`/`curl` 等 | Debian 源 | 内网 apt 镜像源，或走 5.2 直接跳过构建 |
| 构建镜像过程中 | `pip install -e ".[all]"` | PyPI | 内网 PyPI 镜像（5.3） |
| 构建镜像过程中 | `npm ci` / `npm install -g @colbymchenry/codegraph` | npm Registry | 内网 npm 镜像（5.3） |
| 运行期 | OAuth 登录、配置拉取 | 代码托管平台 | `HTTPS_PROXY`/`https_proxy`，见 [环境变量](../usage/server-environment-variables.md) |
| 运行期 | AI 模型调用 | 模型服务端点 | 指向内网 OpenAI 兼容端点（5.4），**不要留公网默认值** |
| 运行期 | Agent CLI（`opencode` / `codearts`）调用模型 | 模型服务端点 | 在 Agent CLI 自己的配置里改成内网端点 |
| 运行期（可选） | 对象存储 | OBS / S3 | `OBS_ENDPOINT` 指内网对象存储；不用就保持 `OBS_ENABLED=false` |

## 5.2 路线 A：外网构建镜像，内网导入（推荐）

内网里既没有 apt 源也没有 pip 源时，这是唯一不折腾的做法。**构建只在联网机器上做一次，内网只负责 `load`**。

### 外网机器：构建并导出

```bash
git clone https://github.com/grape-dev/grape.git
cd grape
cp .env.example .env
python3 -c "import secrets; print(secrets.token_urlsafe(48))"   # 填到 .env 的 JWT_SECRET

cd deploy
docker compose --env-file ../.env build
```

四个应用容器都从 `deploy/Dockerfile` 构建（`context: ..`），compose 自动命名，项目名取自 compose 文件所在目录名 `deploy`：

```bash
docker save -o grape-images.tar \
  deploy-grape-server:latest \
  deploy-grape-event-server:latest \
  deploy-grape-worker-server:latest \
  deploy-grape-insight-server:latest \
  nginx:1.27-alpine \
  grafana/alloy:v1.5.1
```

> **别漏后两个**。`deploy/docker-compose.yml` 里 `nginx` 与 `alloy` 是 `image:` 直接引用的基础镜像，`docker compose up -d` 会把它们一起拉起来；只导四个应用镜像时，内网 `up` 会卡在 `pull access denied`。
> `alloy` 是可观测性采集容器（挂 `docker.sock` 读容器日志），内网不需要采集时可以把这个服务从 compose 里注释掉再 `up`。

### 内网机器：导入并启动

```bash
docker load -i grape-images.tar
docker images | grep -E "grape|nginx|alloy"     # 六个镜像都在

git clone <内网 git 镜像>/grape.git && cd grape   # 代码本身也要进内网
cp .env.example .env                             # 填同一个 JWT_SECRET
cp configs/server-config.example.json configs/server-config.json   # 改 server_base_url

cd deploy
docker compose --env-file ../.env up -d          # 注意：不带 --build，不要触发重建
docker compose --env-file ../.env ps
```

`up -d` 之后是**离线状态下的常规验证**，与联网部署一致：`curl -f http://localhost/api/health` 返回 `status: ok`，`docker compose ps` 全部 `healthy`。

> 升级也走同一条路：外网 `git pull` + `build` + `save`，内网 `load` + `up -d`（不带 `--build`）。分域库 / MySQL 多库模式的升级顺序仍然不能省，见 [升级、备份与回滚](./03-upgrade-backup.md)。

## 5.3 路线 B：内网自建镜像源，直接构建

内网允许访问内部镜像源（Nexus / Artifactory / 各类 mirror）时，可以让构建在内网完成，好处是升级不用来回搬 tar。

三处需要改，都在 `deploy/Dockerfile` 里，改之前先确认内网源地址：

| 依赖 | Dockerfile 位置 | 改法 |
|---|---|---|
| apt | `apt-get update && apt-get install ...`（两处：Go 工具链阶段与运行镜像阶段） | 在 `apt-get update` 前把 `/etc/apt/sources.list.d/debian.sources` 指向内网源 |
| pip | `RUN pip install --no-cache-dir -e ".[all]"` | 加 `-i <内网 PyPI 索引>`，或用 `PIP_INDEX_URL` 构建参数 |
| npm | `npm ci --no-audit --no-fund || npm install ...` 与 `npm install -g --prefix /opt/codegraph ...` | 前置 `npm config set registry <内网 npm 源>` |

### apt 走明文 HTTP 时的签名失败

内网 apt 源如果只有 `http://`，而链路中间有做内容改写 / 代理缓存的设备，`apt-get update` 会报 `InRelease` 校验失败（`Hash Sum mismatch`、`NOSPLIT` 一类），**这不是源坏了**，是中间设备改了响应体或长度。

按顺序试，不要直接 `[trusted=yes]` 关掉签名校验：

1. 让内网源改用 `https://`——这是标准做法，能根治；
2. 源只有 HTTP 时，把代理设备设成**透传**（不改写 body、不改 `Content-Length`、不拆 `chunked`）；
3. 实在不行，在联网机器上把 deb 包下全，用 `dpkg -i` 离线装，绕开 apt 的索引校验。

### pip / npm 的内网源不要写进仓库

`deploy/Dockerfile` 是受版本管理的文件。只在内网临时构建而改它，会让 `git pull` 每次都冲突。两种干净做法：

- 用构建参数（`PIP_INDEX_URL` / `NPM_CONFIG_REGISTRY`）传入，不改文件；
- 或者维护一个只在内网用的 compose override（`deploy/docker-compose.offline.yml`），把 `build.args` 放进去，`up` 时 `-f` 叠加。

## 5.4 把 AI 模型指向内网端点

平台自带的模型配置**不通过环境变量**下发，走管理面写数据库（表 `grape_t_system_llm_credentials`）。所以内网部署时这一步必须在浏览器里做一次。

1. 用管理员账号登录，进「管理 → 系统模型」；
2. 新增一条凭据：`provider` 选 OpenAI 兼容，`base_url` 填内网网关地址（形如 `http://llm.intranet.local/v1`），`model` 填网关上的模型名，`api_key` 填内网网关自己的密钥（内网网关若不校验可留占位值）；
3. 保存后点「测试」确认连通，再启用。

> **一条引擎只能存一条凭据**：该表对 `engine_type` 有唯一约束，同一个引擎再存第二条会**覆盖**前一条，不会并存。需要「同一个引擎、两套不同 `base_url`/模型」时，见 issue 里的说明——目前只能一次用一套，切换靠改这条记录。
> 只影响**平台侧**的模型调用（场景技能、知识库问答等）。Agent CLI（`opencode` / `codearts`）有自己的模型配置，要单独改，否则流水线里的执行仍然会去连公网端点。

**内网必须显式确认没有公网出口**：模型、OAuth、对象存储三处的默认值都指向公网服务。装完先在容器里验证一次：

```bash
docker compose --env-file ../.env exec grape-server \
  python -c "import socket;print(socket.gethostbyname('api.openai.com'))"
```

这条命令如果在内网能解析出公网地址，说明还有出口或 DNS 转发，需要交给网络侧封掉——**否则用户的一次模型调用就可能把内部仓库内容带出去**。

## 5.5 内网部署检查清单

| 项 | 确认方式 |
|---|---|
| 六个镜像都在内网宿主机 | `docker images` 能看到 4 个 `deploy-grape-*` + `nginx` + `alloy` |
| `up` 没触发构建/拉取 | `docker compose ps` 无 `pull` 报错，日志里没有 `Building` |
| 服务健康 | `curl -f http://localhost/api/health` → `status: ok` |
| `.env` 与 `configs/` 在内网机器上重建过 | `JWT_SECRET` 已填；`configs/server-config.json` 里的 `server_base_url` 是内网可访问地址 |
| 登录渠道可用 | 内网无法连 GitCode/GitHub 时，登录页只剩本地账号入口；先建好管理员账号 |
| 模型指向内网 | 管理 → 系统模型里只有内网 `base_url`，没有公网默认值 |
| Agent CLI 指向内网 | 容器内 `which opencode`，并确认其配置文件里的模型端点 |
| 无公网出口 | 5.4 的 `socket.gethostbyname` 探测失败（解析不到公网域名）即为符合预期 |
