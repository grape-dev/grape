#!/usr/bin/env bash
# 单仓安装：把 open-source-compliance-review 落到一个 Grape 托管仓，建单节点 qa 场景（--subscribe 时开 PR 订阅）。
# 只读友好：--dry-run 只打印命令，不写平台、不落盘。
set -euo pipefail

OWNER=""; REPO=""; SKILL_ID=""; SCENE_NAME="代码合规检查"; BRANCH=""; SUBSCRIBE=0; DRY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --owner) OWNER="$2"; shift 2;;
    --repo) REPO="$2"; shift 2;;
    --skill-id) SKILL_ID="$2"; shift 2;;
    --scene-name) SCENE_NAME="$2"; shift 2;;
    --branch) BRANCH="$2"; shift 2;;
    --subscribe) SUBSCRIBE=1; shift;;
    --dry-run) DRY=1; shift;;
    -h|--help) sed -n '2,3p' "$0"; exit 0;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

[ -n "$OWNER" ] && [ -n "$REPO" ] || { echo "--owner/--repo required" >&2; exit 2; }
[ -n "$SKILL_ID" ] || { echo "--skill-id required (skills upload 返回的 id)" >&2; exit 2; }
REPO_FULL="$OWNER/$REPO"

echo "== 0) 前置 =="
command -v grape >/dev/null || { echo "grape CLI 未安装" >&2; exit 1; }
grape --version
grape refresh >/dev/null

# --- 临时目录统一片段（references/temp-dir-snippet.md）---
TMP="${TASK_TMPDIR:-${SESSION_DIR:-}}"
[ -n "$TMP" ] || TMP="$(mktemp -d)" || exit 1
mkdir -p "$TMP" 2>/dev/null || TMP="$(mktemp -d)" || exit 1
if ! ( : > "$TMP/.grape-write-probe.$$" ) 2>/dev/null; then
  TMP="$(mktemp -d)" || exit 1
fi
rm -f "$TMP/.grape-write-probe.$$" 2>/dev/null
RUN="$(mktemp -d "$TMP/run.XXXXXX")" || exit 1
# --- 片段结束：后续临时文件一律写 "$RUN/..." ---
trap 'rm -rf "$RUN"' EXIT
NODES="$RUN/scene.json"; OPTS="$RUN/opts.json"

if [ "$DRY" = "1" ]; then
  echo "[dry-run] grape scenes check name --name \"$SCENE_NAME\" --scope repo --repo $REPO_FULL --json-out"
  echo "[dry-run] grape scenes create --repo $REPO_FULL --json @{scene_body.json} --json-out   # 返回 scene_id"
  echo "[dry-run] grape scenes advanced options set --repo $REPO_FULL --scene_id {scene_id} --json @{opts.json} --json-out"
  echo "[dry-run] grape scenes detail --repo $REPO_FULL --scene_id {scene_id} --json-out"
  if [ "$SUBSCRIBE" = "1" ]; then
    echo "[dry-run] grape scenes update --repo $REPO_FULL --scene_id {scene_id} --json '{\"pr_subscription_enabled\":\"true\"}' --json-out"
  fi
  echo "(dry-run 结束：未写平台、未落盘)"
  exit 0
fi

echo "== 1) 场景查重 =="
grape scenes check name --name "$SCENE_NAME" --scope repo --repo "$REPO_FULL" --json-out

echo "== 2) 建场景（单节点 qa → open-source-compliance-review）=="
cat > "$NODES" <<JSON
{"name":"$SCENE_NAME","scope":"repo","description":"开源合规 + 代码坏味道 双轨 PR 审查（单节点，只出报告）","nodes":[{"id":"qa","tag":"qa","skill":"open-source-compliance-review","skill_id":$SKILL_ID,"mode":"emit","next":"done","handoff":"complete","enabled":true}],"pr_subscription_enabled":false}
JSON
CREATE_OUT="$(grape scenes create --repo "$REPO_FULL" --json @"$NODES" --json-out)"
echo "$CREATE_OUT"
SCENE_ID="$(printf '%s' "$CREATE_OUT" | python -c 'import sys,json; print(json.load(sys.stdin).get("scene_id") or "")' 2>/dev/null || true)"
if [ -z "$SCENE_ID" ]; then
  SCENE_ID="$(printf '%s' "$CREATE_OUT" | sed -n 's/.*"scene_id"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')"
fi
[ -n "$SCENE_ID" ] || { echo "未能从 create 返回解析 scene_id" >&2; exit 3; }
echo "scene_id=$SCENE_ID"

echo "== 3) 场景变量（无 secret；仅在显式 --branch 时写 work_branch）=="
if [ -n "$BRANCH" ]; then
  printf '{"work_branch":"%s","custom_fields":[]}' "$BRANCH" > "$OPTS"
  grape scenes advanced options set --repo "$REPO_FULL" --scene_id "$SCENE_ID" --json @"$OPTS" --json-out
else
  echo "(skip) 未指定 --branch：沿用仓默认分支，不写 work_branch"
fi

echo "== 4) 回读（逐节点 resolvable / scope_check.ok）=="
grape scenes detail --repo "$REPO_FULL" --scene_id "$SCENE_ID" --json-out

if [ "$SUBSCRIBE" = "1" ]; then
  echo "== 5) 开 PR 订阅 =="
  grape scenes update --repo "$REPO_FULL" --scene_id "$SCENE_ID" --json '{"pr_subscription_enabled":"true"}' --json-out
fi

echo "== 完成：请用一条测试 PR 验派发 =="
