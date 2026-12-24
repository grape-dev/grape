
ARG PYTHON_VERSION=3.12
ARG NODE_VERSION=22

FROM python:${PYTHON_VERSION}-slim-bookworm AS pydeps

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=120

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential libffi-dev libssl-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build

COPY pyproject.toml ./

RUN pip install --prefix=/install ".[mysql,obs,im]"

FROM node:${NODE_VERSION}-bookworm-slim AS frontend

WORKDIR /build

COPY src/api/frontend/app/package.json src/api/frontend/app/package-lock.json ./src/api/frontend/app/
RUN npm ci --no-audit --no-fund --prefix ./src/api/frontend/app

COPY src/api/frontend ./src/api/frontend

WORKDIR /build/src/api/frontend/app
RUN npm run build

FROM node:${NODE_VERSION}-bookworm-slim AS engines

ARG OPENCODE_VERSION=1.19.5
ARG CODEGRAPH_VERSION=1.6.2
ARG TARGETARCH

RUN npm i -g --prefix /opt/engines opencode-ai@${OPENCODE_VERSION} \
    && npm cache clean --force \
    && /opt/engines/bin/opencode --version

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

FROM python:${PYTHON_VERSION}-slim-bookworm AS runtime

ARG GRAPE_PROCESS=mgmt
ARG GRAPE_REVISION=dev

RUN apt-get update && apt-get install -y --no-install-recommends \
        git curl ca-certificates tzdata bubblewrap tini openssh-client \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid 10001 grape \
    && useradd --uid 10001 --gid grape --create-home --shell /usr/sbin/nologin grape

ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app \
    PATH=/opt/engines/bin:/home/grape/.local/bin:/usr/local/bin:/usr/bin:/bin \
    HOME=/home/grape \
    GRAPE_PROCESS_ROLE=${GRAPE_PROCESS} \
    GRAPE_REVISION=${GRAPE_REVISION} \
    GRAPE_AUTO_DETECT_URL=false \
    DEVOPS_WORKSPACE_DIR=/app/data/workspaces \
    DEVOPS_DB_BACKEND=mysql

COPY --from=pydeps /install /usr/local
COPY --from=engines /opt/engines /opt/engines
COPY --from=engines /opt/codegraph /opt/codegraph

WORKDIR /app

COPY --chown=root:root pyproject.toml ./
COPY --chown=root:root src       ./src
COPY --chown=root:root apps      ./apps
COPY --chown=root:root scripts   ./scripts
COPY --chown=grape:grape configs   ./configs
COPY --chown=root:root help      ./help
COPY --chown=root:root contracts ./contracts
COPY --chown=root:root assets    ./assets
COPY --chown=root:root .grape/skills ./.grape/skills

COPY --from=frontend /build/src/api/frontend/static-dist ./src/api/frontend/static-dist
COPY --from=frontend /build/src/api/frontend/shell-dist  ./src/api/frontend/shell-dist

COPY --chown=root:root docker/entrypoint.sh /app/docker-entrypoint.sh
RUN chmod 0755 /app/docker-entrypoint.sh

ARG TEMPLATES_REF=6c57364d1b4bc16504e7c6b3d20f103fd29fcb11
RUN TEMPLATES_REF=${TEMPLATES_REF} bash scripts/sync_templates.sh \
    && test -s configs/project-templates.json \
    && test -d examples/ \
    && chown -R grape:grape examples/

RUN mkdir -p /app/data/community_uploads /home/grape/.config/opencode \
             /home/grape/.cache /home/grape/.local/bin \
    && ln -sfn /app/data/community_uploads /app/src/api/data \
    && chown -R grape:grape /app/data /home/grape/.config /home/grape/.cache /home/grape/.local \
    && chown grape:grape /home/grape \
    && chmod 0750 /home/grape \
    && chmod -R 0750 /app/data

USER grape


EXPOSE 38081 38082 38083 38084

HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
    CMD sh -c 'curl -fsS "http://127.0.0.1:${GRAPE_PORT:-38081}/health" || exit 1'

ENTRYPOINT ["/usr/bin/tini", "--", "/app/docker-entrypoint.sh"]
CMD ["mgmt"]