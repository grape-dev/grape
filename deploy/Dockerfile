FROM python:3.12-slim AS go-toolchain
ARG GO_VERSION=1.26.11
ARG GO_SHA256_AMD64=9849f4e04ee35303714e34fbc3ac8ab44ea3e448a95aa182f91e3b9b79c710ec
ARG GO_SHA256_ARM64=6c2f29b458b5add0835f18b776f69c8881a6d88428f1484a6da55755e620757e
ARG GOPROXY_URL=https://mirrors.aliyun.com/goproxy/,direct
ARG GO_WARM_MODULES="golang.org/x/mod@v0.20.0"

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl && \
    rm -rf /var/lib/apt/lists/*

RUN set -eux; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in \
      amd64) goarch=amd64; sha="${GO_SHA256_AMD64}" ;; \
      arm64) goarch=arm64; sha="${GO_SHA256_ARM64}" ;; \
      *) echo "unsupported architecture: $arch" >&2; exit 1 ;; \
    esac; \
    url="https://dl.google.com/go/go${GO_VERSION}.linux-${goarch}.tar.gz"; \
    curl -fsSL "$url" -o /tmp/go.tgz; \
    echo "${sha}  /tmp/go.tgz" | sha256sum -c -; \
    rm -rf /usr/local/go; \
    tar -C /usr/local -xzf /tmp/go.tgz; \
    rm -f /tmp/go.tgz; \
    /usr/local/go/bin/go version

ENV GOTOOLCHAIN=local \
    GOPROXY=${GOPROXY_URL} \
    GOMODCACHE=/root/go/pkg/mod
RUN mkdir -p "${GOMODCACHE}"; \
    set -eu; \
    tmp="$(mktemp -d)"; cd "$tmp"; \
    if ! ( /usr/local/go/bin/go mod init grape-go-cache-warm >/dev/null 2>&1 \
           && for m in ${GO_WARM_MODULES}; do /usr/local/go/bin/go mod download "$m" || exit 1; done ); then \
      echo "warning: go module cache warm-up incomplete (GOPROXY unreachable?); tasks will fetch modules at run time" >&2; \
    fi; \
    cd /; rm -rf "$tmp"; \
    true

FROM python:3.12-slim

WORKDIR /app

ARG GOPROXY_URL=https://mirrors.aliyun.com/goproxy/,direct

# 镜像可复现：引擎与 codegraph 版本固定（opencode 1.18.x 与 1.19.x 的 provider schema 不同，
# 不 pin 会出现同一份代码在不同时间构建出不同引擎）。模板仓 ref 可用 --build-arg 固定到 tag。
ARG OPENCODE_VERSION=1.19.5
ARG CODEGRAPH_VERSION=1.6.2
ARG TEMPLATES_REF=main

ARG GRAPE_PROCESS=worker
ARG JQ_VERSION=1.7.1
ARG JQ_SHA256_AMD64=5942c9b0934e510ee61eb3e30273f1b3fe2590df93933a93d7c58b81d19c8ff5
ARG JQ_SHA256_ARM64=4dd2d8a0661df0b22f1bb9a1f9830f06b6f3b8f7d91211a1ef5d7c4f06a8b4a5
ARG GRADLE_VERSION=8.13
ARG GRADLE_DIST_URL=
ARG ANDROID_COMPILE_SDK=35
ARG ANDROID_BUILD_TOOLS=35.0.0
ARG ANDROID_CMDLINE_TOOLS_URL=
ARG HTTP_TIMEOUT=120
ARG HTTP_RETRY=3
ARG INSTALL_ANDROID_TOOLCHAIN=true

ENV GRADLE_VERSION=${GRADLE_VERSION} \
    ANDROID_COMPILE_SDK=${ANDROID_COMPILE_SDK} \
    ANDROID_BUILD_TOOLS=${ANDROID_BUILD_TOOLS}

# 系统依赖——gcc/g++ 编译 C 扩展（bcrypt/cffi 等）
# git/curl/ca-certificates：模板同步（scripts/sync_templates.sh 走 git clone）、
# 配置种子兜底下载、TLS 证书链
# jq：技能链路（coding-runbook / grape-test-coding）以 `jq -r` 提取 CLI 字段；
# 镜像内缺真实 jq（占位桩）时链路静默取空（Issue #6422）
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc g++ git curl ca-certificates && \
    rm -rf /var/lib/apt/lists/*

RUN set -eux; \
    _arch="$(dpkg --print-architecture)"; \
    case "$_arch" in \
      amd64) _sha="${JQ_SHA256_AMD64}" ;; \
      arm64) _sha="${JQ_SHA256_ARM64}" ;; \
      *) echo "unsupported architecture: $_arch" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://github.com/jqlang/jq/releases/download/jq-${JQ_VERSION}/jq-linux-${_arch}" -o /tmp/jq; \
    echo "${_sha}  /tmp/jq" | sha256sum -c -; \
    install -m 0755 /tmp/jq /usr/local/bin/jq; \
    rm -f /tmp/jq /root/.local/bin/jq; \
    /usr/local/bin/jq --version

# 构建期断言：jq 必须是真实可执行。判据不在此另写一份（「两处各写一份 → 探针输入/期望值
# 一改只剩一处生效」PR #3427 F2），而是 COPY worker 启动期同一探针模块实跑：占位桩
# （非零退出）或空输出让构建直接失败，坏镜像不进入 worker（Issue #6422）。
COPY src/domains/runtime/engine/jq_guard.py /tmp/jq_guard.py
RUN python3 /tmp/jq_guard.py --contract && rm -f /tmp/jq_guard.py

# Python 依赖（Issue #699 Phase 0: pyproject.toml replaces requirements.txt）
# 安装全部可选依赖（mysql + obs + im），生产部署需全部功能
COPY pyproject.toml .
RUN pip install --no-cache-dir -e ".[all]"

# 执行引擎 opencode（宿主与托管都需要：缺它任务直接报 "no available engine"）。
# node 22 是引擎运行时，装完**不卸载**——历史坑：purge nodejs/npm 会把引擎依赖的 node 一起删掉。
RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - && \
    apt-get install -y --no-install-recommends nodejs && \
    npm i -g opencode-ai@${OPENCODE_VERSION} && \
    npm cache clean --force && \
    rm -rf /var/lib/apt/lists/* && \
    opencode --version

# Issue #666 (M3): 引擎基线镜像预装 codegraph（project-info 全量生成引擎）。
# 分发形式：npm 平台二进制包 @colbymchenry/codegraph（自包含：内置 node 运行时 + Rust 内核，
# bin/codegraph 可直接执行，见 scripts/install-codegraph.sh 注释）——非 pip 包。
# 安装位置：独立 prefix /opt/codegraph；bin 软链到 /usr/local/bin。
# best-effort：安装失败不阻断镜像构建，运行时走降级路径并显式告警（src/project_info/builder.py）。
# 与上游差异：不再 purge nodejs——引擎（opencode）依赖 node，purge 会连带破坏引擎。
RUN ( npm install -g --prefix /opt/codegraph @colbymchenry/codegraph@${CODEGRAPH_VERSION} \
      && ln -sf /opt/codegraph/bin/codegraph /usr/local/bin/codegraph \
      || echo "warning: codegraph install failed, project-info will run degraded with warning" ) \
 && ( codegraph --version \
      || ( echo "warning: codegraph unavailable, project-info will run degraded with warning"; rm -f /usr/local/bin/codegraph ) )

# 代码
COPY . .

# 前端构建产物：vite build → src/api/frontend/static-dist（vite base=/static-vue/）
# 仓库不提交产物（.gitignore 已忽略 static-dist），必须在构建期生成；否则 /static-vue/*
# 会被 SPA 兜底返回 index.html，表现为页面停在「加载中…」且无任何样式。node 22 已在上方安装。
RUN cd src/api/frontend/app \
    && (npm ci --no-audit --no-fund || npm install --no-audit --no-fund) \
    && npm run build

# 官方项目模板：configs/project-templates.json 与 examples/<模板>/ 都不入库，
# 必须构建期铺入，否则 UI 模板页为空。必须放在 COPY . . 之后：脚本在 scripts/ 下，
# 且不能被随后的一次 COPY 覆盖。可用 --build-arg TEMPLATES_REF=<tag> 固定模板版本。
# best-effort：模板仓不可达不阻断构建（运行时 entrypoint 会再试一次），
# 与 codegraph 的降级风格一致；如需硬保证，可在构建后检查 /app/configs/project-templates.json。
RUN TEMPLATES_REF=${TEMPLATES_REF} bash scripts/sync_templates.sh \
    || echo "warning: template sync failed at build time; the runtime entrypoint will retry"

COPY --from=go-toolchain /usr/local/go /usr/local/go
COPY --from=go-toolchain /root/go/pkg/mod /root/go/pkg/mod

# 默认 .env（Issue #452: SQLite + OBS 关闭，生产环境通过环境变量覆盖）
# 审查修复: COPY .env.example .env，确保容器内始终有 /app/.env，不再依赖宿主 bind mount
COPY .env.example .env

# 时区
ENV TZ=Asia/Shanghai
RUN ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

# Issue #452: 内网/Docker 环境关闭公网 IP 探测
ENV GRAPE_AUTO_DETECT_URL=false

# 本镜像的单容器默认入口是 main:app（见文件末 CMD），对应托管引导的 `single` 角色。
# 四服务 compose 的每个 service 用 environment 覆盖为 server|event|worker|insight。
ENV GRAPE_PROCESS_ROLE=single

ENV PATH="/app/.venv/bin:/usr/local/go/bin:/opt/bin:/usr/local/sbin:/usr/local/bin:/root/.local/bin:/usr/sbin:/usr/bin:/sbin:/bin" \
    GOTOOLCHAIN=auto \
    GOPROXY=${GOPROXY_URL} \
    GOMODCACHE=/root/go/pkg/mod
RUN go version && command -v go

# 托管平台启动引导：补 JWT 密钥、对外基址、引擎模型配置。
# 默认惰性——只有检测到平台环境变量（RAILWAY_* / PUBLIC_DOMAIN / SERVER_BASE_URL / LLM_API_KEY）
# 或显式 GRAPE_HOSTED_BOOTSTRAP=1 才接管；否则原样 exec 下面的 CMD，自建行为不变。
COPY deploy/hosted/entrypoint.sh /usr/local/bin/docker-entrypoint.sh
COPY deploy/hosted/engine-identity.sh /usr/local/bin/engine-identity.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]

EXPOSE 3000

# 只启动 3000 主服务——main:app 已包含所有路由（含 webhook + A2A + runtime API）
# 不启动 8080——run_webhook:app 是冗余的，main:app 已注册 webhook_router（main.py 第 119 行）
CMD ["uvicorn", "src.api.main:app", "--host", "0.0.0.0", "--port", "3000", "--no-proxy-headers"]