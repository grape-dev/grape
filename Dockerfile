#
# Grape 生产镜像。镜像由 GRAPE_PROCESS 参数选择，各镜像共用依赖层、
# 引擎层与前端产物层，运行时装配按角色区分。
#
#   docker buildx bake
#   docker build --build-arg GRAPE_PROCESS=worker -t grape-worker .
#
# GRAPE_REVISION 写入镜像标签与 org.opencontainers.image.revision。

ARG PYTHON_VERSION=3.12
ARG NODE_VERSION=22

############################
# Stage 1：Python 依赖
############################
FROM python:${PYTHON_VERSION}-slim-bookworm AS pydeps

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=120

# 编译期依赖只存在于本层。最终镜像不含编译器与头文件。
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential libffi-dev libssl-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build

# 清单单独 COPY：源码变动命中缓存，依赖不变就不重装。
COPY pyproject.toml ./

# mysql / obs / im 是生产运行所需（MySQL 后端、OBS 对象存储、飞书 IM）。
# 装到 /install 前缀，下一阶段整体搬入 /usr/local；不用 -e，避免镜像里留 .pth
# 与可编辑安装的构建产物。
RUN pip install --prefix=/install ".[mysql,obs,im]"

############################
# Stage 2：前端产物
############################
FROM node:${NODE_VERSION}-bookworm-slim AS frontend

WORKDIR /build

# lockfile 精确还原依赖，npm ci 只读 package-lock.json。
COPY src/api/frontend/app/package.json src/api/frontend/app/package-lock.json ./src/api/frontend/app/
RUN npm ci --no-audit --no-fund --prefix ./src/api/frontend/app

# 整个 frontend 目录按原层级复制：构建脚本从 app/scripts/ 上溯两级定位
# src/api/frontend，再读同级的 shell/js；平铺到别的目录会让这个相对路径失效。
COPY src/api/frontend ./src/api/frontend

WORKDIR /build/src/api/frontend/app
# vite build → src/api/frontend/static-dist（base=/static-vue/）
# npm run build 里的 build-shell-legacy 步骤 → src/api/frontend/shell-dist/js
# 两者缺一：页面停在「加载中」，或样式全丢。必须构建期生成。
RUN npm run build

############################
# Stage 3：引擎 CLI
############################
FROM node:${NODE_VERSION}-bookworm-slim AS engines

# 引擎版本固定到具体版本：provider schema 随小版本变化，
# 不固定会让同一份代码在不同时间构建出行为不同的引擎。
ARG OPENCODE_VERSION=1.19.5
ARG CODEGRAPH_VERSION=1.6.2
# 平台包按架构分发并自带 node 运行时；运行时镜像不含 node，因此装平台包。
ARG TARGETARCH

RUN npm i -g --prefix /opt/engines opencode-ai@${OPENCODE_VERSION} \
    && npm cache clean --force \
    && /opt/engines/bin/opencode --version

# TARGETARCH 由 BuildKit 按目标平台注入（amd64 / arm64），映射到包的平台后缀。
RUN set -e; \
    case "${TARGETARCH}" in \
        amd64) _plat=linux-x64 ;; \
        arm64) _plat=linux-arm64 ;; \
        *) echo "unsupported TARGETARCH=${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    npm install -g --prefix /opt/codegraph \
        "@colbymchenry/codegraph-${_plat}@${CODEGRAPH_VERSION}" \
    && ln -sf "/opt/codegraph/lib/node_modules/@colbymchenry/codegraph-${_plat}/bin/codegraph" \
              /opt/engines/bin/codegraph \
    && /opt/engines/bin/codegraph --version

############################
# Stage 4：运行时
############################
FROM python:${PYTHON_VERSION}-slim-bookworm AS runtime

ARG GRAPE_PROCESS=mgmt
ARG GRAPE_REVISION=dev
ARG JQ_VERSION=1.7.1
ARG JQ_SHA256_AMD64=5942c9b0934e510ee61eb3e30273f1b3fe2590df93933a93d7c58b81d19c8ff5
ARG JQ_SHA256_ARM64=4dd2d8a0661df0b22f1bb9a1f9830f06b6f3b8f7d91211a1ef5d7c4f06a8b4a5

# 运行时系统包：
#   git        worker 建 worktree、提交、推送；mgmt 的仓库托管
#   curl       健康检查与模板同步
#   tzdata     TZ=Asia/Shanghai
#   bubblewrap worker 的 Agent 文件系统沙箱（GRAPE_AGENT_SANDBOX=on 时启用）
#   tini       PID 1 信号转发，保证 SIGTERM 能传到 uvicorn 做优雅排空
#   openssh    worker 对 SSH 形式的 git remote 取凭据（不是所有部署都走 HTTPS）
RUN apt-get update && apt-get install -y --no-install-recommends \
        git curl ca-certificates tzdata bubblewrap tini openssh-client \
    && rm -rf /var/lib/apt/lists/*

# 非 root 运行。固定 UID/GID：容器与宿主共享卷时属主必须对得上。
RUN groupadd --gid 10001 grape \
    && useradd --uid 10001 --gid grape --create-home --shell /usr/sbin/nologin grape \
    && rm -f /home/grape/.local/bin/jq /root/.local/bin/jq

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
    rm -f /tmp/jq; \
    /usr/local/bin/jq --version

COPY --chown=root:root src/domains/runtime/engine/jq_guard.py /tmp/jq_guard.py
RUN python3 /tmp/jq_guard.py --contract && rm -f /tmp/jq_guard.py

ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app \
    PATH=/opt/bin:/opt/engines/bin:/usr/local/bin:/usr/bin:/bin \
    HOME=/home/grape \
    GRAPE_PROCESS_ROLE=${GRAPE_PROCESS} \
    GRAPE_REVISION=${GRAPE_REVISION} \
    GRAPE_AUTO_DETECT_URL=false \
    # 工作区固定在 /app/data 下：应用侧按 WORKSPACE_DIR/../data 推 Issue 附件目录，
    # 落到家目录会把附件路径推到 /home/grape/data，那里不是可写卷。
    DEVOPS_WORKSPACE_DIR=/app/data/workspaces \
    DEVOPS_DB_BACKEND=mysql

COPY --from=pydeps /install /usr/local
COPY --from=engines /opt/engines /opt/engines
# codegraph 平台包自包含 node 运行时，与 opencode 分开装在不同前缀；
# 运行时的 /opt/engines/bin/codegraph 是指向 /opt/codegraph 的软链，两处都要搬入。
COPY --from=engines /opt/codegraph /opt/codegraph

WORKDIR /app

# 源码以只读方式装入，归 root 所有，运行用户只读。
# 运行期需要写的一律落在卷上（数据、工作区、引擎家目录）。
COPY --chown=root:root pyproject.toml ./
COPY --chown=root:root src       ./src
COPY --chown=root:root apps      ./apps
COPY --chown=root:root scripts   ./scripts
# configs 存放配置而非代码，运行期需要写入（server-config.json、security.json、
# cubesandbox-config.json），属主给运行用户。其余源码目录保持 root，运行用户只读。
COPY --chown=grape:grape configs   ./configs
COPY --chown=root:root help      ./help
COPY --chown=root:root contracts ./contracts
COPY --chown=root:root assets    ./assets
COPY --chown=root:root .grape/skills ./.grape/skills

# 前端产物由前端阶段产出，各镜像共用该层。
COPY --from=frontend /build/src/api/frontend/static-dist ./src/api/frontend/static-dist
COPY --from=frontend /build/src/api/frontend/shell-dist  ./src/api/frontend/shell-dist

COPY --chown=root:root docker/entrypoint.sh /app/docker-entrypoint.sh
RUN chmod 0755 /app/docker-entrypoint.sh

# 官方项目模板：configs/project-templates.json 与 examples/<模板>/ 不入库，
# 构建期从模板仓铺入。缺失时模板页为空、readiness 报 templates missing，
# 因此这里失败即构建失败——运行时没有可靠的外网，也不该把功能缺失带到线上。
# 默认值是模板仓的提交 sha，不是分支名：分支 tip 会移动，同一 commit 重复构建
# 会得到不同模板。需要新模板时显式覆盖该 build-arg。
ARG TEMPLATES_REF=6c57364d1b4bc16504e7c6b3d20f103fd29fcb11
RUN TEMPLATES_REF=${TEMPLATES_REF} bash scripts/sync_templates.sh \
    && test -s configs/project-templates.json \
    && test -d examples/ \
    && chown -R grape:grape examples/

# 运行期目录由 entrypoint 在启动时创建，这里只建立必须随镜像分发的软链：
# Community 上传目录按 src/api/ 同目录的 data/ 生成，源码树只读，软链到可写卷。
# 家目录不整体作卷：bind mount 覆盖时宿主属主与容器 UID 不一致，写工作区直接 EACCES。
RUN mkdir -p /app/data/community_uploads /home/grape/.config/opencode \
             /home/grape/.cache /home/grape/.local/bin \
    && ln -sfn /app/data/community_uploads /app/src/api/data \
    && chown -R grape:grape /app/data /home/grape/.config /home/grape/.cache /home/grape/.local \
    && chown grape:grape /home/grape \
    && chmod 0750 /home/grape \
    && chmod -R 0750 /app/data

ARG GRADLE_VERSION=8.13
ARG ANDROID_COMPILE_SDK=35
ARG ANDROID_BUILD_TOOLS=35.0.0
ARG GRADLE_DIST_URL=
ARG ANDROID_CMDLINE_TOOLS_URL=
ARG HTTP_TIMEOUT=120
ARG HTTP_RETRY=3
ARG INSTALL_ANDROID_TOOLCHAIN=true
ENV GRADLE_USER_HOME=/opt/gradle-user-home \
    ANDROID_HOME=/opt/android-sdk \
    ANDROID_SDK_ROOT=/opt/android-sdk \
    GRADLE_VERSION=${GRADLE_VERSION} \
    ANDROID_COMPILE_SDK=${ANDROID_COMPILE_SDK} \
    ANDROID_BUILD_TOOLS=${ANDROID_BUILD_TOOLS}

RUN if [ "${GRAPE_PROCESS}" = "worker" ] && [ "${INSTALL_ANDROID_TOOLCHAIN}" = "true" ]; then \
      apt-get update \
      && apt-get install -y --no-install-recommends openjdk-17-jdk-headless unzip \
      && rm -rf /var/lib/apt/lists/* \
      && { GRADLE_DIST_URL="${GRADLE_DIST_URL}" \
           ANDROID_CMDLINE_TOOLS_URL="${ANDROID_CMDLINE_TOOLS_URL}" \
           HTTP_TIMEOUT="${HTTP_TIMEOUT}" HTTP_RETRY="${HTTP_RETRY}" \
             bash /app/scripts/install-android-toolchain.sh --prefix /opt \
           || echo "warning: android toolchain layer failed; runtime preflight will report env_missing"; } \
      && if [ -d /opt/gradle-user-home ]; then chown -R grape:grape /opt/gradle-user-home; fi \
      && if [ -d /opt/android-sdk ]; then chown -R grape:grape /opt/android-sdk; fi \
    fi

USER grape

# 不声明 VOLUME：卷由编排接管（compose.yaml 的 volumes 段）。镜像层声明会让
# 直接 docker run 时自动创建匿名卷，这些卷难以定位与备份，容器删除后数据随之丢失。

# 各进程监听端口，编排与网关按此接线，容器间以服务名互相访问。
EXPOSE 38081 38082 38083 38084

# /health 只接受回环来源，容器内探测满足该条件；端口按角色取运行期的 GRAPE_PORT。
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
    CMD sh -c 'curl -fsS "http://127.0.0.1:${GRAPE_PORT:-38081}/health" || exit 1'

ENTRYPOINT ["/usr/bin/tini", "--", "/app/docker-entrypoint.sh"]
CMD ["mgmt"]