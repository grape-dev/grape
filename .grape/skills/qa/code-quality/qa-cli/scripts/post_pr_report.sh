#!/usr/bin/env bash
# post_pr_report.sh — 将 QA 汇总报告发布为同一 PR 的**单槽**评论。
#
# 单槽语义（marker 固定为 `[QA Agent] 🧪`）：
#   命中 1 条 → PATCH 更新该条；
#   命中 0 条 → 新建；
#   命中 >1 条 → 更新最早一条并显式告警（不删除任何既有评论）。
#
# fail-loud：token 缺失 / 定位失败 / PATCH 非 2xx / 回读未命中 → stderr 告警且退出码非 0，
#            不存在「未找到 token，跳过旧报告清理」这类静默路径。
#
# 用法：
#   printf '%s\n' "$REPORT_BODY" | scripts/post_pr_report.sh \
#     --repo owner/name --pr 123 [--archive-note TEXT] [--dry-run]
#   scripts/post_pr_report.sh --self-check
#
# 约束：只走 grape CLI；不写死 token / 仓库 / PR 号；临时文件写任务私有目录 `$RUN/...`。
set -u

MARKER='[QA Agent] 🧪'
ARCHIVE_LABEL='报告已存归档仓：'
REPO=""
PR=""
ARCHIVE_NOTE=""
DRY_RUN=0
SELF_CHECK=0

usage() {
  cat >&2 <<'EOF'
用法: post_pr_report.sh --repo owner/name --pr N [--archive-note TEXT] [--dry-run]
       post_pr_report.sh --self-check
报告正文从 stdin 读取；--archive-note 会在报告内追加「报告已存归档仓：{TEXT}」。
EOF
}

fail() { printf '[post_pr_report][ERROR] %s\n' "$*" >&2; }
warn() { printf '[post_pr_report][WARN] %s\n' "$*" >&2; }

plan_action() {
  # $@ = 命中的评论 id（升序）；输出 create / update id=<n> / update id=<n> duplicate=<m>
  local count=$#
  if [ "$count" -eq 0 ]; then
    echo "create"
    return 0
  fi
  if [ "$count" -eq 1 ]; then
    echo "update id=$1"
    return 0
  fi
  echo "update id=$1 duplicate=$((count - 1))"
}

self_check() {
  local ok=0 got
  got="$(plan_action)"
  if [ "$got" = "create" ]; then echo "self-check [OK] 0 条构造 -> create"; else fail "0 条构造期望 create，实得 $got"; ok=1; fi
  got="$(plan_action 11)"
  if [ "$got" = "update id=11" ]; then echo "self-check [OK] 1 条构造 -> update 首条"; else fail "1 条构造期望 update id=11，实得 $got"; ok=1; fi
  got="$(plan_action 11 22)"
  if [ "$got" = "update id=11 duplicate=1" ]; then echo "self-check [OK] 2 条构造 -> update 首条 + duplicate 告警"; else fail "2 条构造期望 update id=11 duplicate=1，实得 $got"; ok=1; fi
  if [ "$ok" -eq 0 ]; then echo "self-check [OK] 单槽断言全部通过（0 / 1 / 2 条）"; fi
  return "$ok"
}

while [ $# -gt 0 ]; do
  case "$1" in
    --repo) REPO="${2:-}"; shift 2 ;;
    --repo=*) REPO="${1#*=}"; shift ;;
    --pr) PR="${2:-}"; shift 2 ;;
    --pr=*) PR="${1#*=}"; shift ;;
    --archive-note) ARCHIVE_NOTE="${2:-}"; shift 2 ;;
    --archive-note=*) ARCHIVE_NOTE="${1#*=}"; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --self-check) SELF_CHECK=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) fail "未知参数：$1"; usage; exit 2 ;;
  esac
done

if [ "$SELF_CHECK" -eq 1 ]; then
  self_check
  exit $?
fi

[ -n "$REPO" ] || { fail "--repo 缺失（形如 owner/name）"; usage; exit 2; }
case "$REPO" in
  */*) ;;
  *) fail "--repo 必须是 owner/name（实际：$REPO）"; exit 2 ;;
esac
case "$PR" in
  ''|*[!0-9]*) fail "--pr 必须是数字（实际：${PR:-<空>}）"; exit 2 ;;
esac
OWNER="${REPO%%/*}"
NAME="${REPO#*/}"
[ -n "$OWNER" ] && [ -n "$NAME" ] || { fail "--repo 不能是 owner/ 或 /name（实际：$REPO）"; exit 2; }

if [ "$DRY_RUN" -eq 0 ]; then
  # Issue #6562：三态判据——scrub 引擎下 GRAPE_SESSION_TOKEN 恒为空，凭据只在
  # GRAPE_AUTH_FILE（0600 且非空）；READY 位为 1 也算已认证。
  { [ "${GRAPE_AUTH_READY:-}" = "1" ] \
    || [ -n "${GRAPE_SESSION_TOKEN:-}" ] \
    || { [ -n "${GRAPE_AUTH_FILE:-}" ] && [ -r "${GRAPE_AUTH_FILE}" ] && [ -s "${GRAPE_AUTH_FILE}" ]; }; } \
    || { fail "认证不可用（GRAPE_AUTH_READY / GRAPE_SESSION_TOKEN / GRAPE_AUTH_FILE 均不可用），拒绝在无凭据下发布报告"; exit 1; }
fi

# --- 临时目录统一片段：任务私有目录 + 每次运行唯一子目录 ---
TMP="${TASK_TMPDIR:-${SESSION_DIR:-}}"
[ -n "$TMP" ] || TMP="$(mktemp -d)" || { fail "无法创建临时目录"; exit 1; }
mkdir -p "$TMP" 2>/dev/null || TMP="$(mktemp -d)" || { fail "无法创建临时目录"; exit 1; }
RUN="$(mktemp -d "$TMP/run.XXXXXX")" || { fail "无法创建本次运行目录"; exit 1; }
trap 'rm -rf "$RUN"' EXIT
# --- 片段结束 ---

BODY="$(cat)"
[ -n "$BODY" ] || { fail "报告正文为空（从 stdin 读取）"; exit 1; }

case "$BODY" in
  "$MARKER"*) : ;;
  *) BODY="$MARKER
$BODY" ;;
esac

if [ -n "$ARCHIVE_NOTE" ]; then
  case "$BODY" in
    *"$ARCHIVE_LABEL"*) : ;;
    *) BODY="$BODY

> $ARCHIVE_LABEL$ARCHIVE_NOTE" ;;
  esac
fi

# --- 主判据 review_head_sha：正文缺失时从平台 head.sha 注入，无法取得即 fail-loud ---
case "$BODY" in
  *review_head_sha=*) : ;;
  *)
    if [ "$DRY_RUN" -eq 0 ]; then
      HEAD_SHA="$(grape git-repo pulls get --owner "$OWNER" --repo "$NAME" --number "$PR" --json-out 2>/dev/null \
        | python3 -c 'import json,sys; d=json.load(sys.stdin); print((d.get("head") or {}).get("sha") or "")' 2>/dev/null)"
      [ -n "$HEAD_SHA" ] || { fail "报告正文缺少 review_head_sha，且无法从 pulls get 取得 head.sha"; exit 1; }
      BODY="$BODY

review_head_sha=${HEAD_SHA:0:8}"
    fi
    ;;
esac
if [ "$DRY_RUN" -eq 0 ]; then
  case "$BODY" in
    *review_head_sha=*) : ;;
    *) fail "报告正文缺少 review_head_sha 主判据"; exit 1 ;;
  esac
fi

printf '%s' "$BODY" > "$RUN/report-body.md"
python3 - "$RUN/report-body.md" "$RUN/report.json" <<'PY'
import json
import sys

body = open(sys.argv[1], encoding="utf-8").read()
with open(sys.argv[2], "w", encoding="utf-8") as f:
    json.dump({"body": body}, f, ensure_ascii=False)
PY
[ $? -eq 0 ] || { fail "报告 JSON 构造失败"; exit 1; }

# --- 分页定位本 PR 内含 marker 的评论 id（升序）---
locate_ids() {
  : > "$RUN/ids.txt"
  local page=1 per=100 n total=0
  while [ "$page" -le 50 ]; do
    if ! grape git-repo pulls comments list --owner "$OWNER" --repo "$NAME" --number "$PR" \
        --page "$page" --per_page "$per" --order asc --json-out > "$RUN/page.json" 2> "$RUN/page.err"; then
      fail "定位失败：comments list 第 $page 页返回非 0（$(tr '\n' ' ' < "$RUN/page.err")）"
      return 1
    fi
    n="$(python3 - "$RUN/page.json" "$MARKER" "$RUN/ids.txt" <<'PY'
import json
import sys

path, marker, out = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
except Exception as exc:  # noqa: BLE001
    print("PARSE_ERROR:%s" % exc, file=sys.stderr)
    sys.exit(2)
items = data if isinstance(data, list) else (data.get("comments") or data.get("items") or [])
with open(out, "a", encoding="utf-8") as f:
    for c in items:
        body = (c.get("body") or "").lstrip()
        if body.startswith(marker):
            cid = c.get("id")
            if cid is None:
                cid = c.get("note_id")
            if cid is not None:
                f.write("%s\n" % cid)
print(len(items))
PY
)"
    if [ $? -ne 0 ] || [ -z "$n" ]; then
      fail "定位失败：comments list 第 $page 页出参不可解析"
      return 1
    fi
    total=$((total + n))
    [ "$n" -lt "$per" ] && break
    page=$((page + 1))
  done
  if [ "$page" -gt 50 ]; then
    fail "定位失败：评论分页超过 50 页仍未拉全"
    return 1
  fi
  sort -n "$RUN/ids.txt" | awk 'NF && !seen[$0]++'
  return 0
}

IDS="$(locate_ids)" || exit 1
# shellcheck disable=SC2086
PLAN="$(plan_action $IDS)"
COUNT="$(printf '%s\n' $IDS | sed '/^$/d' | wc -l | tr -d ' ')"

case "$PLAN" in
  create)
    if [ "$DRY_RUN" -eq 1 ]; then
      echo "dry-run: marker 命中 0 条 -> 将新建报告评论"
      exit 0
    fi
    if ! grape git-repo pulls comments create --owner "$OWNER" --repo "$NAME" --number "$PR" \
        --json @"$RUN/report.json" --json-out > "$RUN/create.json" 2> "$RUN/create.err"; then
      fail "新建报告失败：comments create 返回非 0（$(tr '\n' ' ' < "$RUN/create.err")）"
      exit 1
    fi
    NEW_ID="$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d.get("id") or d.get("note_id") or "")' "$RUN/create.json" 2>/dev/null)"
    [ -n "$NEW_ID" ] || { fail "新建报告未返回可验证的评论 id"; exit 1; }
    echo "published: create comment_id=$NEW_ID"
    ;;
  update\ id=*)
    TARGET_ID="${PLAN#update id=}"
    TARGET_ID="${TARGET_ID%% *}"
    if [ "$COUNT" -gt 1 ]; then
      warn "marker 命中 $COUNT 条（>1），更新最早一条 id=$TARGET_ID，其余保留待人工清理"
    fi
    if [ "$DRY_RUN" -eq 1 ]; then
      echo "dry-run: marker 命中 $COUNT 条 -> 将更新 id=$TARGET_ID"
      exit 0
    fi
    if ! grape git-repo pulls comments update --owner "$OWNER" --repo "$NAME" --number "$PR" \
        --comment_id "$TARGET_ID" --json @"$RUN/report.json" --json-out > "$RUN/update.json" 2> "$RUN/update.err"; then
      fail "更新报告失败：comments update id=$TARGET_ID 返回非 0（$(tr '\n' ' ' < "$RUN/update.err")）"
      exit 1
    fi
    # 回读核对：PATCH 成功但未落地时不得静默通过
    RECHECK="$(locate_ids)" || exit 1
    if ! printf '%s\n' "$RECHECK" | grep -qx "$TARGET_ID"; then
      fail "更新回读失败：id=$TARGET_ID 未在评论列表中命中（PATCH 未落地）"
      exit 1
    fi
    echo "published: update comment_id=$TARGET_ID"
    ;;
  *)
    fail "内部错误：无法识别的发布计划（$PLAN）"
    exit 1
    ;;
esac