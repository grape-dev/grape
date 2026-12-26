#!/usr/bin/env bash
# Grape · 托管平台启动引导（幂等；平台环境变量是唯一事实来源）
#
# 做四件事，全部可重复执行：
#   1) JWT_SECRET     - 卷上没有就生成一次并落盘（否则每次重部署换密钥，所有人被踢下线）
#   2) 对外基址       - SERVER_BASE_URL > PUBLIC_DOMAIN > 平台注入的域名（RAILWAY_PUBLIC_DOMAIN 是示例，
#                       其他平台提供 PUBLIC_DOMAIN / SERVER_BASE_URL 效果相同）
#   3) 项目模板       - configs/project-templates.json 与 examples/ 不入库，启动时按需从模板仓同步
#   4) 引擎模型配置   - 用 LLM_* 变量生成 $HOME/.config/opencode/opencode.json
# 然后交回原始 CMD。
set -eu

_HAS_PROXY_HEADERS=0
_HAS_FORWARDED_ALLOW_IPS=0
for _arg in "$@"; do
  case "$_arg" in
    --proxy-headers) _HAS_PROXY_HEADERS=1 ;;
    --forwarded-allow-ips|--forwarded-allow-ips=*) _HAS_FORWARDED_ALLOW_IPS=1 ;;
  esac
done
if [ "$_HAS_PROXY_HEADERS" = "1" ] && [ "$_HAS_FORWARDED_ALLOW_IPS" = "0" ]; then
  set -- "$@" --forwarded-allow-ips "${GRAPE_FORWARDED_ALLOW_IPS:-127.0.0.1}"
fi

# 托管引导默认惰性：1 = 总是执行，0 = 从不，未设置 = 自动探测。
# 自动探测只看「平台信号」（平台注入的域名 / PUBLIC_DOMAIN / SERVER_BASE_URL），
# **不看 LLM_API_KEY**：自建用户为了跑任务必然要设 LLM_API_KEY，若据此判定托管，
# 会改写自建环境的 HOME、configs/server-config.json 与引擎配置（见 deploy/README 说明）。
# 托管平台若只提供模型 key、不注入域名，请显式设 GRAPE_HOSTED_BOOTSTRAP=1。
HOSTED="${GRAPE_HOSTED_BOOTSTRAP:-auto}"
if [ "$HOSTED" = "auto" ]; then
  if [ -n "${RAILWAY_PUBLIC_DOMAIN:-}" ] || [ -n "${RAILWAY_ENVIRONMENT_NAME:-}" ] \
     || [ -n "${RAILWAY_PROJECT_ID:-}" ] || [ -n "${PUBLIC_DOMAIN:-}" ] \
     || [ -n "${SERVER_BASE_URL:-}" ]; then
    HOSTED=1
  else
    HOSTED=0
  fi
fi
if [ "$HOSTED" != "1" ]; then
  echo "[entrypoint] hosted bootstrap disabled (GRAPE_HOSTED_BOOTSTRAP=$HOSTED) -> exec as-is"
  exec "$@"
fi

# 极简环境（env -i、部分 distroless）可能没有 HOME，兜底给一个可写路径，避免 set -u 直接崩。
: "${HOME:=/root}"; export HOME

# 挂了持久卷时把引擎家目录放到卷上，模型配置才能跨重部署存活；没有卷则不动 HOME。
if [ -d /app/data ]; then
  export HOME="${GRAPE_ENGINE_HOME:-/app/data/engine-home}"
fi

# 角色分流（C5 灰度阶段一）：worker 执行容器对 /app/configs 是只读挂载，任何写 configs 的
# 引导都必须跳过；其余角色维持原逻辑。角色是托管引导的必要事实源，非法值直接报错——
# 静默继续会把只读冲突推迟到运行期才暴露。missing 归属单容器入口（见 DEFAULT_ROLE）。
# 四服务 compose/systemd 显式声明 server|event|worker|insight。
#
# 单容器入口 = deploy/Dockerfile 的 main:app：它同时承载 mgmt/event/insight 全部路由，
# 不属于四进程任一角色，但必须照常写 configs（server-config.json/模板/种子），否则模板页与
# OAuth 回调起不来。`single` 只是托管引导的写盘口径，不改 main:app 的域/DDL/契约归属：
# 它在 kernel 的域判定里判不出域（与未设角色一致），openapi_merge 仍按 legacy 合并四进程契约。
DEFAULT_ROLE="single"
ROLE="$(printf '%s' "${GRAPE_PROCESS_ROLE:-}" | tr '[:upper:]' '[:lower:]')"
if [ -z "$ROLE" ]; then ROLE="$DEFAULT_ROLE"; fi
case "$ROLE" in
  server|event|worker|insight|single) ;;
  *)
    echo "[entrypoint] ERROR: invalid GRAPE_PROCESS_ROLE='${GRAPE_PROCESS_ROLE}' (expected server|event|worker|insight|single, empty defaults to single)" >&2
    exit 1 ;;
esac
export GRAPE_PROCESS_ROLE="$ROLE"
# worker 只读 configs → 跳过一切 configs 写盘；其余角色照旧。
if [ "$ROLE" = "worker" ]; then WRITES_CONFIGS=0; else WRITES_CONFIGS=1; fi

DATA="${DEVOPS_DATA_DIR:-/app/data}"
# 写盘目录可注入，仅为让分流可被测试隔离；生产默认即 /app/configs、/app/examples。
CONFIGS="${GRAPE_CONFIGS_DIR:-/app/configs}"
EXAMPLES="${GRAPE_EXAMPLES_DIR:-/app/examples}"
mkdir -p "$DATA" "$HOME/.config/opencode"
if [ "$WRITES_CONFIGS" = "1" ]; then mkdir -p "$CONFIGS"; fi

# ---------- 0) 引擎/设备身份：跨重部署必须稳定 ----------
# Identity derivation lives in deploy/hosted/engine-identity.sh (sourceable + testable).
# The helper is COPYed to /usr/local/bin alongside this entrypoint (see deploy/Dockerfile),
# so dirname "$0" reliably resolves to the same directory.
. "$(dirname "$0")/engine-identity.sh"
derive_engine_identity

# ---------- 1) JWT_SECRET ----------
# Issue #7912：worker 是 agent 执行容器，不读取/生成/导出 JWT_SECRET。
if [ "$ROLE" = "worker" ]; then
  echo "[entrypoint] worker role: JWT_SECRET not generated, not exported"
elif [ -z "${JWT_SECRET:-}" ]; then
  if [ -f "$DATA/.jwt_secret" ]; then
    JWT_SECRET=$(cat "$DATA/.jwt_secret")
    JWT_SRC="volume"
  else
    JWT_SECRET=$(python3 -c 'import secrets;print(secrets.token_urlsafe(48))')
    printf '%s' "$JWT_SECRET" > "$DATA/.jwt_secret"
    chmod 600 "$DATA/.jwt_secret"
    JWT_SRC="generated"
  fi
  export JWT_SECRET
  echo "[entrypoint] JWT_SECRET <- ${JWT_SRC}"
fi

# ---------- 2) 对外基址 ----------
# configs/ 被 .dockerignore 排除，运行时生成；优先级 SERVER_BASE_URL > PUBLIC_DOMAIN > 平台注入域名。
BASE_URL=""
BASE_SRC=""
if [ -n "${SERVER_BASE_URL:-}" ]; then
  BASE_URL="${SERVER_BASE_URL%/}"; BASE_SRC="SERVER_BASE_URL"
elif [ -n "${PUBLIC_DOMAIN:-}" ]; then
  BASE_URL="https://${PUBLIC_DOMAIN}"; BASE_SRC="PUBLIC_DOMAIN"
elif [ -n "${RAILWAY_PUBLIC_DOMAIN:-}" ]; then
  BASE_URL="https://${RAILWAY_PUBLIC_DOMAIN}"; BASE_SRC="RAILWAY_PUBLIC_DOMAIN"
fi
if [ -n "$BASE_URL" ]; then
  # webhook 路由随 git 主机不同（GitCode 是 /webhook/gitcode），其他主机可覆盖。
  WEBHOOK_PATH="${WEBHOOK_PATH:-/webhook/gitcode}"
  if [ "$WRITES_CONFIGS" = "1" ]; then
    printf '{"server_base_url":"%s","webhook_url":"%s%s"}\n' \
      "$BASE_URL" "$BASE_URL" "$WEBHOOK_PATH" > "$CONFIGS/server-config.json"
    echo "[entrypoint] server_base_url <- ${BASE_SRC} (${BASE_URL})"
  else
    echo "[entrypoint] worker role: skip server-config.json (configs is read-only)"
  fi
  HOST="${BASE_URL#http://}"; HOST="${HOST#https://}"; HOST="${HOST%%/*}"
  export TRUSTED_HOSTS="${TRUSTED_HOSTS:-$HOST}"
else
  echo "[entrypoint] WARN: neither SERVER_BASE_URL nor PUBLIC_DOMAIN / RAILWAY_PUBLIC_DOMAIN is available - server-config.json not written; OAuth callbacks will point at localhost:3000" >&2
fi

# ---------- 3) 项目模板（幂等） ----------
# configs/project-templates.json 与 examples/<模板>/ 都不入库，缺了 UI 模板页就是空的。
# 同步路径按优先级：脚本（git clone，需要 git）> 显式 TEMPLATES_TARBALL_URL > GitHub codeload 推导。
# 模板仓地址可配置：TEMPLATES_REPO（任意 git 托管）/ TEMPLATES_REF（分支或 tag）。
if [ "$WRITES_CONFIGS" != "1" ]; then
  echo "[entrypoint] worker role: skip template sync (configs is read-only)"
elif [ ! -s "$CONFIGS/project-templates.json" ] \
   || [ ! -d "$EXAMPLES" ] \
   || [ -z "$(find "$EXAMPLES" -mindepth 1 -maxdepth 1 -type d 2>/dev/null | head -1)" ]; then
  TPL_REPO="${TEMPLATES_REPO:-https://gitcode.com/grape-dev/grape-template.git}"
  TPL_REF="${TEMPLATES_REF:-main}"
  echo "[entrypoint] templates missing -> syncing from ${TPL_REPO}@${TPL_REF}"
  TPL_DONE=0

  # 3a) 首选：仓库自带同步脚本（git clone，脚本会把模板铺进 examples/ 与 configs/）
  if command -v git >/dev/null 2>&1 && [ -f /app/scripts/sync_templates.sh ] \
     && timeout "${TEMPLATES_SYNC_TIMEOUT:-120}" env GIT_TERMINAL_PROMPT=0 \
          TEMPLATES_REPO="$TPL_REPO" TEMPLATES_REF="$TPL_REF" bash /app/scripts/sync_templates.sh; then
    echo "[entrypoint] templates synced (script)"
    TPL_DONE=1
  fi

  # 3b) 兜底一：显式归档地址（内网镜像、自建 GitLab、无 git 环境都能用）
  if [ "$TPL_DONE" != "1" ] && [ -n "${TEMPLATES_TARBALL_URL:-}" ]; then
    TPL_STAGE=$(mktemp -d)
    if curl -fsSL --retry 1 --max-time 90 "$TEMPLATES_TARBALL_URL" -o "$TPL_STAGE/t.tgz" \
       && tar xzf "$TPL_STAGE/t.tgz" -C "$TPL_STAGE"; then
      TPL_SRC=$(find "$TPL_STAGE" -mindepth 1 -maxdepth 1 -type d | head -1)
      # 守卫：归档没有顶层目录时 $TPL_SRC 为空，`for d in "$TPL_SRC"/*/` 会退化成遍历系统根目录
      # （/bin、/etc、/proc…），对每个根目录执行 rm -rf + cp -a，最坏是 cp /proc 失败后在 set -e 下
      # 中断启动、或把 /app 递归拷进 /app/examples/app。为空就直接跳过。
      if [ -z "${TPL_SRC:-}" ]; then
        echo "[entrypoint] WARN: archive has no top-level directory; skipping template sync" >&2
      else
        mkdir -p "$EXAMPLES" "$CONFIGS"
        for d in "$TPL_SRC"/*/; do
          n=$(basename "$d"); [ "$n" = ".git" ] && continue
          rm -rf "$EXAMPLES/$n"; cp -a "$d" "$EXAMPLES/$n"
        done
        if [ -f "$TPL_SRC/project-templates.json" ]; then
          cp -a "$TPL_SRC/project-templates.json" "$CONFIGS/project-templates.json"
        fi
        echo "[entrypoint] templates synced (TEMPLATES_TARBALL_URL)"
        TPL_DONE=1
      fi
    else
      echo "[entrypoint] WARN: TEMPLATES_TARBALL_URL fetch failed" >&2
    fi
    rm -rf "$TPL_STAGE"
  fi

  # 3c) 兜底二：GitHub 主机可按 codeload 归档推导（GitCode 无归档端点，不猜 URL）
  if [ "$TPL_DONE" != "1" ]; then
    case "$TPL_REPO" in
      *github.com*)
        TPL_SLUG=$(printf '%s' "$TPL_REPO" | sed -e 's#^.*github\.com[/:]##' -e 's#\.git$##')
        TPL_TB="https://codeload.github.com/${TPL_SLUG}/tar.gz/refs/heads/${TPL_REF}"
        TPL_STAGE=$(mktemp -d)
        if curl -fsSL --retry 1 --max-time 90 "$TPL_TB" -o "$TPL_STAGE/t.tgz" \
           && tar xzf "$TPL_STAGE/t.tgz" -C "$TPL_STAGE"; then
          TPL_SRC=$(find "$TPL_STAGE" -mindepth 1 -maxdepth 1 -type d | head -1)
          # 同 3b 的守卫：$TPL_SRC 为空时不能进入复制循环（否则遍历 /*/ 并误删误拷）。
          if [ -z "${TPL_SRC:-}" ]; then
            echo "[entrypoint] WARN: archive has no top-level directory; skipping template sync" >&2
          else
            mkdir -p "$EXAMPLES" "$CONFIGS"
            for d in "$TPL_SRC"/*/; do
              n=$(basename "$d"); [ "$n" = ".git" ] && continue
              rm -rf "$EXAMPLES/$n"; cp -a "$d" "$EXAMPLES/$n"
            done
            if [ -f "$TPL_SRC/project-templates.json" ]; then
              cp -a "$TPL_SRC/project-templates.json" "$CONFIGS/project-templates.json"
            fi
            echo "[entrypoint] templates synced (codeload)"
            TPL_DONE=1
          fi
        else
          echo "[entrypoint] WARN: codeload fetch failed" >&2
        fi
        rm -rf "$TPL_STAGE"
        ;;
    esac
  fi

  if [ "$TPL_DONE" != "1" ]; then
    echo "[entrypoint] WARN: template sync unavailable (template page may be empty)." >&2
    echo "[entrypoint]        mirror the template repo and set TEMPLATES_REPO, or set TEMPLATES_TARBALL_URL." >&2
  fi
else
  echo "[entrypoint] templates present (skip sync)"
fi

# ---------- 3b) 官方配置种子（agent 类型 / pipelines / …） ----------
# configs/*.json 默认被 .dockerignore 排除，镜像里可能一个都没有；缺 agent-description.json 时
# agent_type 表无法播种，Agents 页会全部 404（"Agent 类型未配置: vod"）。
# 这里按并集清单兜底：新老两代用到的种子文件都覆盖，缺哪个拉哪个，多拉的文件在镜像里无害。
CFG_BASE="${GRAPE_CONFIG_RAW_BASE:-https://raw.githubusercontent.com/grape-dev/grape/main/configs}"
SEEDS="agent-description.json agent-skill-mapping.json default-scene.json engine-selection.json pipelines.json credential-filter.json onboarding-templates.json scene-precheck.json"
# 刻意不含 global-bot-token.json：它是 .gitignore 忽略的运行时 bot token，不是种子；
# 从远端下载也不成立（raw 基址同样取不到被 gitignore 的文件），应用侧对缺失已有兜底。
# 先探一次源是否可达（8s）：不可达就整体跳过，避免在受限网络里 9 个文件各等 15s 拖住启动。
# 镜像里已按 .dockerignore 白名单带了种子，这里只是缺文件时的兜底。
if [ "$WRITES_CONFIGS" != "1" ]; then
  echo "[entrypoint] worker role: skip config seed download (configs is read-only)"
else
  SEED_NET=1
  for _f in $SEEDS; do
    [ -s "$CONFIGS/$_f" ] && continue
    if ! curl -fsS --max-time 8 -o /dev/null "$CFG_BASE/$_f" 2>/dev/null; then
      SEED_NET=0
    fi
    break
  done
  if [ "$SEED_NET" = "1" ]; then
    for _f in $SEEDS; do
      [ -s "$CONFIGS/$_f" ] && continue
      if curl -fsSL --retry 1 --max-time 15 "$CFG_BASE/$_f" -o "$CONFIGS/$_f" 2>/dev/null; then
        echo "[entrypoint] config seed fetched: $_f"
      else
        rm -f "$CONFIGS/$_f"
        echo "[entrypoint] WARN: config seed unavailable: $_f" >&2
      fi
    done
  else
    echo "[entrypoint] WARN: config seed source unreachable ($CFG_BASE) - using the seeds baked into the image" >&2
  fi
fi

# ---------- 4) 引擎模型配置 ----------
# 为什么不用顶层 providers 写法：opencode 1.18.x/1.19.x 只认经典 provider.<id> 块，
# npm 必须是 @ai-sdk/openai-compatible，且 baseURL 放在 options 里；
# 用 providers + package + 顶层 baseURL 会得到 "Provider not found" / "Failed to initialize provider"。
if [ -n "${LLM_API_KEY:-}" ]; then
  CFG="$HOME/.config/opencode/opencode.json"
  mkdir -p "$(dirname "$CFG")"
  PID="${LLM_PROVIDER_ID:-custom}"
  # Provider 预设：只给 LLM_PROVIDER + LLM_API_KEY 就能用。全部是 OpenAI 兼容协议；
  # 其他厂商留空 LLM_PROVIDER 并填 LLM_BASE_URL。
  # 没有 /models 端点的厂商打标记，跳过注定失败的探测调用并要求显式 LLM_MODEL。
  NO_MODEL_LIST=0
  case "${LLM_PROVIDER:-}" in
    openai)     DEF_BASE="https://api.openai.com/v1" ;;
    openrouter) DEF_BASE="https://openrouter.ai/api/v1" ;;
    gemini)     DEF_BASE="https://generativelanguage.googleapis.com/v1beta/openai" ;;
    groq)       DEF_BASE="https://api.groq.com/openai/v1" ;;
    anthropic)  DEF_BASE="https://api.anthropic.com/v1"; NO_MODEL_LIST=1 ;;
    deepseek)   DEF_BASE="https://api.deepseek.com/v1" ;;
    *)          DEF_BASE="" ;;
  esac
  BASE="${LLM_BASE_URL:-$DEF_BASE}"
  if [ -z "$BASE" ]; then
    echo "[entrypoint] WARN: neither LLM_BASE_URL nor an LLM_PROVIDER preset was given; the engine may not resolve an endpoint" >&2
  fi
  LLM_BASE_URL="$BASE" \
  LLM_MODEL_ID="${LLM_MODEL:-}" \
  LLM_PROVIDER_ID="$PID" \
  LLM_NO_MODEL_LIST="$NO_MODEL_LIST" \
  OPENCODE_CFG="$CFG" \
  python3 - <<'PY'
import json, os, sys, urllib.request

base = (os.environ.get("LLM_BASE_URL") or "").strip()
mid = (os.environ.get("LLM_MODEL_ID") or "").strip()
pid = (os.environ.get("LLM_PROVIDER_ID") or "custom").strip() or "custom"
cfg_path = os.environ["OPENCODE_CFG"]
api_key = os.environ.get("LLM_API_KEY") or ""


def _write_status(payload):
    """把引擎配置结果写到固定路径，供 /api/health 读取（免鉴权自证）。

    路径与数据卷一致（默认 /app/data），HOME 指向引擎目录时两者可能不同，故显式取数据目录。
    """
    import datetime as _dt
    path = os.environ.get("ENGINE_STATUS_FILE") or os.path.join(
        os.environ.get("DEVOPS_DATA_DIR") or "/app/data", "engine-status.json")
    payload = dict(payload)
    payload["checked_at"] = _dt.datetime.now(_dt.timezone.utc).isoformat()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as _f:
            json.dump(payload, _f, ensure_ascii=False, indent=2)
    except Exception as _e:  # 状态文件写不出不应影响启动
        print(f"[entrypoint] WARN: cannot write engine status file {path}: {_e}", file=sys.stderr)

# LLM_MODEL 可能是 `<provider-id>/<model-id>` 或裸 `<model-id>`：只有前缀**恰好等于 provider id**
# 时才剥离。模型 id 自身可能带斜杠（OpenRouter 的 `anthropic/claude-sonnet-4.5`），
# 无条件 split 会把第一段吃掉，得到非法 id —— 实测表现为启动成功、任务阶段才 404。
# 只剥「恰好等于 provider id」的前缀。不再维护「已知厂商名」白名单去剥首段：
# 那张名单会让 `anthropic/claude-sonnet-4.5` 在 LLM_PROVIDER_ID 缺省（custom）时照样被
# 切成 `claude-sonnet-4.5`，而 `google/gemini-2.5-pro` 却保留首段 —— 同为厂商前缀口径
# 不一致，正是本改动要消除的「启动成功、任务阶段 404」。需要旧写法的部署者把
# LLM_PROVIDER_ID 设为对应 provider 名即可（此时上面 startswith 分支命中）。
if mid.startswith(pid + "/"):
    mid = mid[len(pid) + 1:]

models = {}
def add(m):
    m = (m or "").strip()
    if m and m not in models:
        models[m] = {"name": m}

add(mid)

# 端点若暴露 /models，把返回的模型全部登记，部署者可在 Agent 设置里切换，而不是被钉死一个。
no_list = os.environ.get("LLM_NO_MODEL_LIST") == "1"
disc_err = ""
if base and not no_list:
    try:
        req = urllib.request.Request(
            base.rstrip("/") + "/models",
            headers={"Authorization": f"Bearer {api_key}"},
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode())
        for item in (data.get("data") or []):
            add(item.get("id"))
    except Exception as e:
        # 分类报错：把「填错哪一半」直接说出来，而不是只打异常名。
        kind = type(e).__name__
        detail = str(e)
        code = getattr(e, "code", None)
        if code in (401, 403):
            disc_err = (f"key_rejected ({code}) - the API key was not accepted by {base}; "
                        f"LLM_API_KEY and LLM_BASE_URL are a matched pair")
        elif code == 404:
            disc_err = (f"endpoint_not_found (404) - {base.rstrip('/')}/models returned 404; "
                        f"check LLM_BASE_URL (it must include the /v1 suffix if the API uses one)")
        elif code is not None:
            disc_err = f"http_{code} - {base.rstrip('/')}/models returned HTTP {code}"
        elif kind in ("URLError", "HTTPError", "timeout", "TimeoutError", "socket.timeout"):  # noqa: E501
            disc_err = f"unreachable - cannot reach {base} ({detail}); check the URL and outbound network"
        else:
            disc_err = f"discovery_failed - {kind}: {detail}"
        print(f"[entrypoint] WARN: model discovery skipped: {disc_err}", file=sys.stderr)

if not models:
    print(
        "[entrypoint] ============================================================\n"
        "[entrypoint] ERROR: engine NOT configured - every agent task will fail with\n"
        "[entrypoint]        \"no available engine\" until this is fixed.\n"
        f"[entrypoint]   provider : {pid}\n"
        f"[entrypoint]   endpoint : {base or '<unset>'}\n"
        f"[entrypoint]   reason   : {disc_err or 'endpoint returned an empty model list'}\n"
        "[entrypoint]   fix      : make LLM_API_KEY and LLM_BASE_URL a matched pair\n"
        "[entrypoint]              (the key must be issued by that endpoint), and/or set\n"
        "[entrypoint]              LLM_MODEL explicitly. The container keeps running so\n"
        "[entrypoint]              /api/health stays reachable for diagnosis.\n"
        "[entrypoint] ============================================================",
        file=sys.stderr,
    )
    _write_status({
        "configured": False, "provider": pid, "base_url": base,
        "models": 0, "default_model": "", "probe_ok": False,
        "error": disc_err or "no model available",
    })
    sys.exit(0)

# 没给模型时优先选主流通用模型，而不是字母序第一个（聚合端点动辄几百个模型，顺序无意义）
PREFERRED = [
    "claude-sonnet-4-5", "claude-sonnet-4", "claude-3-7-sonnet",
    "gpt-5", "gpt-4.1", "gemini-2.5-pro", "deepseek-chat", "deepseek-v3",
    "qwen3-coder", "llama-3.3-70b",
]


def pick_default(available):
    lowered = {m.lower(): m for m in available}
    for pref in PREFERRED:
        for k, m in lowered.items():
            if pref in k:
                return m
    return sorted(available)[0]


default_model = f"{pid}/{mid}" if mid else f"{pid}/{pick_default(models)}"
provider = {
    "npm": "@ai-sdk/openai-compatible",
    "options": {"apiKey": "{env:LLM_API_KEY}"},
    "models": models,
}
if base:
    provider["options"]["baseURL"] = base

cfg = {
    "$schema": "https://opencode.ai/config.json",
    "model": default_model,
    "provider": {pid: provider},
}
with open(cfg_path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)

_write_status({
    "configured": True, "provider": pid, "base_url": base,
    "models": len(models), "default_model": default_model,
    # 显式给了 LLM_MODEL 时 models 非空，探测失败不会走到上面的 configured:false 分支；
    # 把探测结论一并写入，避免「key/URL 填错但 /api/health 报已配置、无错误」的失真。
    "probe_ok": not disc_err,
    "error": disc_err,
})
print(
    f"[entrypoint] engine config -> {cfg_path} "
    f"(provider={pid} default={default_model} models={len(models)} baseURL={base or '<unset>'})"
)
PY
else
  echo "[entrypoint] LLM_API_KEY not provided: skipping engine config; tasks will report \"no available engine\"" >&2
fi

# ---------- 4.5) 跨库视图体检（只检查、不修复）----------
# 迁移在应用 import 期执行，启动前无法正确处理"本次发布新增的列/表"，
# 因此这里只体检并显式告警；真正的修复请在重启前跑 scripts/deploy-after-migrate.sh
# （顺序：迁移 → 修复 → 复核 → 重启）。
if [ -n "${DEVOPS_DB_HOST:-}" ] && [ "${DEVOPS_DB_BACKEND:-mysql}" = "mysql" ] \
   && [ -f scripts/domain_view_freshness.py ]; then
  _vf_args=(--check --skip-if-unavailable)
  [ -f scripts/view_owner_known_duplicates.txt ] && \
    _vf_args+=(--known-duplicates scripts/view_owner_known_duplicates.txt)
  python3 scripts/domain_view_freshness.py "${_vf_args[@]}" \
    || echo "[entrypoint] WARN: 跨域视图存在漂移（见上）；请在重启前执行 scripts/deploy-after-migrate.sh" >&2
fi

# ---------- 5) 交回原始 CMD ----------
# Issue #7912：worker 进程环境契约——不含 JWT_SECRET（含 env_file 注入的）。
if [ "$ROLE" = "worker" ]; then unset JWT_SECRET; fi
exec "$@"
