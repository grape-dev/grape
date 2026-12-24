FROM python:3.12-slim

WORKDIR /app

ARG OPENCODE_VERSION=1.19.5
ARG CODEGRAPH_VERSION=1.6.2
ARG TEMPLATES_REF=main

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc g++ git curl ca-certificates && \
    rm -rf /var/lib/apt/lists/*

COPY pyproject.toml .
RUN pip install --no-cache-dir -e ".[all]"

RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - && \
    apt-get install -y --no-install-recommends nodejs && \
    npm i -g opencode-ai@${OPENCODE_VERSION} && \
    npm cache clean --force && \
    rm -rf /var/lib/apt/lists/* && \
    opencode --version

RUN ( npm install -g --prefix /opt/codegraph @colbymchenry/codegraph@${CODEGRAPH_VERSION} \
      && ln -sf /opt/codegraph/bin/codegraph /usr/local/bin/codegraph \
      || echo "warning: codegraph install failed, project-info will run degraded with warning" ) \
 && ( codegraph --version \
      || ( echo "warning: codegraph unavailable, project-info will run degraded with warning"; rm -f /usr/local/bin/codegraph ) )

COPY . .

RUN cd src/api/frontend/app \
    && (npm ci --no-audit --no-fund || npm install --no-audit --no-fund) \
    && npm run build

RUN TEMPLATES_REF=${TEMPLATES_REF} bash scripts/sync_templates.sh \
    || echo "warning: template sync failed at build time; the runtime entrypoint will retry"

COPY .env.example .env

ENV TZ=Asia/Shanghai
RUN ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

ENV GRAPE_AUTO_DETECT_URL=false

ENV GRAPE_PROCESS_ROLE=single

COPY deploy/hosted/entrypoint.sh /usr/local/bin/docker-entrypoint.sh
COPY deploy/hosted/engine-identity.sh /usr/local/bin/engine-identity.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]

EXPOSE 3000

CMD ["uvicorn", "src.api.main:app", "--host", "0.0.0.0", "--port", "3000", "--proxy-headers", "--forwarded-allow-ips=*"]