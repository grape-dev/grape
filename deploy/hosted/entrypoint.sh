#!/usr/bin/env bash
set -eu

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

: "${HOME:=/root}"; export HOME

if [ -d /app/data ]; then
  export HOME="${GRAPE_ENGINE_HOME:-/app/data/engine-home}"
fi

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
if [ "$ROLE" = "worker" ]; then WRITES_CONFIGS=0; else WRITES_CONFIGS=1; fi

DATA="${DEVOPS_DATA_DIR:-/app/data}"
CONFIGS="${GRAPE_CONFIGS_DIR:-/app/configs}"
EXAMPLES="${GRAPE_EXAMPLES_DIR:-/app/examples}"
mkdir -p "$DATA" "$HOME/.config/opencode"
if [ "$WRITES_CONFIGS" = "1" ]; then mkdir -p "$CONFIGS"; fi

. "$(dirname "$0")/engine-identity.sh"
derive_engine_identity

if [ -z "${JWT_SECRET:-}" ]; then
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

if [ "$WRITES_CONFIGS" != "1" ]; then
  echo "[entrypoint] worker role: skip template sync (configs is read-only)"
elif [ ! -s "$CONFIGS/project-templates.json" ] \
   || [ ! -d "$EXAMPLES" ] \
   || [ -z "$(find "$EXAMPLES" -mindepth 1 -maxdepth 1 -type d 2>/dev/null | head -1)" ]; then
  TPL_REPO="${TEMPLATES_REPO:-https://gitcode.com/grape-dev/grape-template.git}"
  TPL_REF="${TEMPLATES_REF:-main}"
  echo "[entrypoint] templates missing -> syncing from ${TPL_REPO}@${TPL_REF}"
  TPL_DONE=0

  if command -v git >/dev/null 2>&1 && [ -f /app/scripts/sync_templates.sh ] \
     && timeout "${TEMPLATES_SYNC_TIMEOUT:-120}" env GIT_TERMINAL_PROMPT=0 \
          TEMPLATES_REPO="$TPL_REPO" TEMPLATES_REF="$TPL_REF" bash /app/scripts/sync_templates.sh; then
    echo "[entrypoint] templates synced (script)"
    TPL_DONE=1
  fi

  if [ "$TPL_DONE" != "1" ] && [ -n "${TEMPLATES_TARBALL_URL:-}" ]; then
    TPL_STAGE=$(mktemp -d)
    if curl -fsSL --retry 1 --max-time 90 "$TEMPLATES_TARBALL_URL" -o "$TPL_STAGE/t.tgz" \
       && tar xzf "$TPL_STAGE/t.tgz" -C "$TPL_STAGE"; then
      TPL_SRC=$(find "$TPL_STAGE" -mindepth 1 -maxdepth 1 -type d | head -1)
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

  if [ "$TPL_DONE" != "1" ]; then
    case "$TPL_REPO" in
      *github.com*)
        TPL_SLUG=$(printf '%s' "$TPL_REPO" | sed -e 's#^.*github\.com[/:]##' -e 's#\.git$##')
        TPL_TB="https://codeload.github.com/${TPL_SLUG}/tar.gz/refs/heads/${TPL_REF}"
        TPL_STAGE=$(mktemp -d)
        if curl -fsSL --retry 1 --max-time 90 "$TPL_TB" -o "$TPL_STAGE/t.tgz" \
           && tar xzf "$TPL_STAGE/t.tgz" -C "$TPL_STAGE"; then
          TPL_SRC=$(find "$TPL_STAGE" -mindepth 1 -maxdepth 1 -type d | head -1)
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

CFG_BASE="${GRAPE_CONFIG_RAW_BASE:-https://raw.githubusercontent.com/grape-dev/grape/main/configs}"
SEEDS="agent-description.json agent-skill-mapping.json default-scene.json engine-selection.json pipelines.json credential-filter.json onboarding-templates.json scene-precheck.json"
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

if [ -n "${LLM_API_KEY:-}" ]; then
  CFG="$HOME/.config/opencode/opencode.json"
  mkdir -p "$(dirname "$CFG")"
  PID="${LLM_PROVIDER_ID:-custom}"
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

if mid.startswith(pid + "/"):
    mid = mid[len(pid) + 1:]

models = {}
def add(m):
    m = (m or "").strip()
    if m and m not in models:
        models[m] = {"name": m}

add(mid)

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

if [ -n "${DEVOPS_DB_HOST:-}" ] && [ "${DEVOPS_DB_BACKEND:-mysql}" = "mysql" ] \
   && [ -f scripts/domain_view_freshness.py ]; then
  _vf_args=(--check --skip-if-unavailable)
  [ -f scripts/view_owner_known_duplicates.txt ] && \
    _vf_args+=(--known-duplicates scripts/view_owner_known_duplicates.txt)
  python3 scripts/domain_view_freshness.py "${_vf_args[@]}" \
    || echo "[entrypoint] WARN: 跨域视图存在漂移（见上）；请在重启前执行 scripts/deploy-after-migrate.sh" >&2
fi

exec "$@"
