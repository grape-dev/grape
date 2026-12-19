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
- `JWT_SECRET` 缺失时容器立刻退出；本地试用也要先 export
- 入口是 nginx（80）：WebUI 与 API 都在 `http://<主机>/`；自检 `curl -fsS http://127.0.0.1/api/health`
- 四进程端口：38080（Mgmt / 用户面 API · IM WS · 前端托管）、38081（Event / webhook · A2A）、38082（Worker / runtime 协议 · tasks · chat）、38083（Insight / 可观测与仪表盘）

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

## 更新与维护

```bash
cd grape
git pull --ff-only                  # 拉取最新代码
pip install -r requirements.txt     # 依赖有变化时重装
```

**国内网络**：源码改用 GitCode 镜像 `git clone https://gitcode.com/grape-dev/grape.git`；pip 依赖加国内镜像源。
