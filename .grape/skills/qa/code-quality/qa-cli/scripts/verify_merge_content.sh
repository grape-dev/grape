#!/usr/bin/env bash
# verify_merge_content.sh — 合入内容核验（qa-runbook.md Step 6b「合入内容核验」唯一定义脚本）
#
# 判定「合入的 head 是否即本轮复审 head、合入内容是否等于复审内容」。
# 输出一行：`VERDICT=<值>[ blocked:<明细>]`（未合入输出 SKIP）；退出码固定 0，调用方按 VERDICT 走出口二分。
# 判定域（五值，缺字段/取证失败落 unverified，不另造 unverified:* 子值）：
#   equal / equal(advanced) / mismatch:head / mismatch:blob / unverified
# 判据（四级、前档命中即停）：
#   ① head 对齐：PR head.sha 与 REVIEW_HEAD 前缀对齐（REVIEW_HEAD 须为 7–40 位十六进制）→ equal
#   ② FF 判据：base.sha == head.sha → equal
#   ③ blob 判据：以合入后目标分支 base.ref 为基准逐文件比对 blob_id，处理新增/删除/改名；
#      ①未命中时，内容与 PR head 一致判 mismatch:head（head 非复审 head），有差异判 mismatch:blob
#   ④ 历史见证：仅在 REVIEW_HEAD == PR_HEAD 同源时启用，目标分支近 100 条 commits 命中 PR_HEAD → equal(advanced)
#
# 依赖环境变量：REPO_OWNER / REPO_NAME（或 REPO_FULL_NAME）、PR_NUMBER、ISSUE_NUMBER（可选）、
#   WORK_BRANCH、NEW_HEAD（可选）、REVIEW_HEAD（可选，未设时按三档取值解析）。
set -u

if [ -z "${REPO_OWNER:-}" ] || [ -z "${REPO_NAME:-}" ]; then
  if [[ "${REPO_FULL_NAME:-}" == */* ]]; then
    REPO_OWNER="${REPO_FULL_NAME%/*}"
    REPO_NAME="${REPO_FULL_NAME#*/}"
  fi
fi
[ -n "${REPO_OWNER:-}" ] && [ -n "${REPO_NAME:-}" ] && [ -n "${PR_NUMBER:-}" ] \
  || { echo "VERDICT=unverified blocked:pr-context-missing"; exit 0; }

# ⓪ 回读取齐（裸对象 / 信封两态；缺键不臆断，缺即按 unverified）
read -r PR_STATE PR_MERGED_AT PR_HEAD PR_BASE_SHA PR_BASE_REF < <(
  timeout 20 grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out 2>/dev/null \
  | python3 -c 'import json,sys
try: d=json.load(sys.stdin)
except Exception: sys.exit(1)
d=d.get("data",d) if isinstance(d,dict) else d
if not isinstance(d,dict): sys.exit(1)
print(d.get("state")or"-",d.get("merged_at")or"-",(d.get("head")or{}).get("sha")or"-",(d.get("base")or{}).get("sha")or"-",(d.get("base")or{}).get("ref")or"-")'
) || { echo "VERDICT=unverified blocked:pull-unreadable"; exit 0; }
PR_REF="${PR_BASE_REF:-${WORK_BRANCH:-}}"
PR_HEAD_LC="${PR_HEAD,,}"
_QADIR="${SESSION_DIR:-${TASK_TMPDIR:-$PWD}}/.qa_state"

if [ "$PR_STATE" = merged ] || [ "$PR_MERGED_AT" != "-" ]; then
  :
else
  echo "SKIP: state=$PR_STATE merged_at=$PR_MERGED_AT（本核算只适用已合入）"
  exit 0
fi

# 报告取数（兼容 grape 0.4.0 schema-2 信封 {data:[…]} 与 legacy 裸数组 / {comments:[…]} / {items:[…]}；
# 只认 [QA Agent] 报告，按 created_at 取最新）
_parse_report_head() {
  python3 -c '
import json, re, sys
raw = sys.stdin.read()
try:
    data = json.loads(raw) if raw.strip() else []
except Exception:
    data = []
items = []
if isinstance(data, list):
    items = data
elif isinstance(data, dict):
    v = data.get("data")
    if isinstance(v, list):
        items = v
    elif isinstance(v, dict):
        items = v.get("comments") or v.get("items") or []
    else:
        items = data.get("comments") or data.get("items") or []
pat = re.compile(r"review_head_sha=([0-9a-fA-F]{7,40})")
best = None
for idx, c in enumerate(items):
    if not isinstance(c, dict):
        continue
    body = c.get("body") or ""
    if not body.startswith("[QA Agent]"):
        continue
    m = pat.search(body)
    if not m:
        continue
    stamp = str(c.get("created_at") or c.get("updated_at") or "")
    key = (stamp, -idx)
    if best is None or key > best[0]:
        best = (key, m.group(1))
print(best[1].lower() if best else "")
'
}

# 复审 head 三档赋值（①NEW_HEAD → ②最近报告 → ③可选缓存）
if [ -z "${REVIEW_HEAD:-}" ] && [ -n "${NEW_HEAD:-}" ]; then REVIEW_HEAD="$NEW_HEAD"; fi
if [ -z "${REVIEW_HEAD:-}" ]; then
  REVIEW_HEAD="$(timeout 20 grape git-repo pulls comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --per_page 100 --json-out 2>/dev/null | _parse_report_head)"
fi
if [ -z "${REVIEW_HEAD:-}" ] && [ -n "${ISSUE_NUMBER:-}" ]; then
  REVIEW_HEAD="$(timeout 20 grape git-repo issues comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --per_page 100 --json-out 2>/dev/null | _parse_report_head)"
fi
if [ -z "${REVIEW_HEAD:-}" ]; then
  REVIEW_HEAD="$(cat "$_QADIR/pr-${PR_NUMBER}.sha" 2>/dev/null || cat "../.last_pr_review/${PR_NUMBER}.sha" 2>/dev/null || true)"
fi

# REVIEW_HEAD 合法性校验（7–40 位十六进制；不合法即 unverified，禁前缀假命中）
REVIEW_HEAD_VALID=0
if [ -n "${REVIEW_HEAD:-}" ]; then
  REVIEW_HEAD="$(printf '%s' "$REVIEW_HEAD" | tr 'A-F' 'a-f' | tr -d '[:space:]')"
  if [[ "$REVIEW_HEAD" =~ ^[0-9a-f]{7,40}$ ]]; then REVIEW_HEAD_VALID=1; fi
fi

# 历史见证（目标分支近 100 条窗口内是否含该 commit；7–40 位前缀对齐），命中即证，未命中不判等
_in_history() {
  timeout 20 grape git-repo commits --owner "$REPO_OWNER" --repo "$REPO_NAME" --sha "$PR_REF" --per_page 100 --json-out 2>/dev/null \
  | python3 -c '
import json, sys
raw = sys.stdin.read()
try: d = json.loads(raw) if raw.strip() else []
except Exception: sys.exit(1)
if isinstance(d, list):
    a = d
elif isinstance(d, dict):
    v = d.get("data")
    if isinstance(v, list):
        a = v
    elif isinstance(v, dict):
        a = v.get("commits") or []
    else:
        a = d.get("commits") or []
else:
    a = []
t = (sys.argv[1] or "").strip().lower()
ok = len(t) >= 7 and any(((c.get("sha") or "").lower()).startswith(t) for c in a if isinstance(c, dict))
sys.exit(0 if ok else 1)
' "$1"
}

# 目标分支侧文件读数（timeout 20 + 429/抖动同值重试 1s→2s→4s ≤3 次；rc 0=有 sha，2=目标侧不存在(404)，1=取证失败）
_content() {
  local p="$1" out rc n=0 d=1
  while :; do
    out="$(timeout 20 grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path "$p" --ref "$PR_REF" --json-out 2>&1)"; rc=$?
    if [ "$rc" -eq 0 ] && [ -n "$out" ]; then
      printf '%s' "$out" | python3 -c 'import json,sys
d=json.load(sys.stdin)
if isinstance(d,dict) and isinstance(d.get("data"),dict): d=d["data"]
print(d.get("sha") or "-") if isinstance(d,dict) else None'
      return 0
    fi
    case "$out" in *"HTTP 404"*) return 2 ;; esac
    n=$((n+1)); [ "$n" -lt 3 ] || return 1
    sleep "$d"; d=$((d*2))
  done
}

VERDICT=""; BLOCKED=""
# ① 复审 head 取值完整性：三档全空 / 非法 / PR 关键字段缺失 → unverified（不判等）
if [ -z "${REVIEW_HEAD:-}" ]; then VERDICT=unverified; BLOCKED="review-head-missing"
elif [ "$REVIEW_HEAD_VALID" != 1 ]; then VERDICT=unverified; BLOCKED="review-head-invalid"
elif [ "$PR_HEAD" = "-" ] || [ -z "$PR_REF" ]; then VERDICT=unverified; BLOCKED="pull-fields-missing"
# ① head 对齐命中即落 equal，不再落到 ③
elif [ "${PR_HEAD_LC:0:${#REVIEW_HEAD}}" = "$REVIEW_HEAD" ]; then VERDICT=equal
# ② FF 判据：base.sha == head.sha
elif [ "$PR_BASE_SHA" = "$PR_HEAD" ]; then VERDICT=equal
else
  # ③ blob 判据：逐文件比对 PR 变更文件在合入后目标分支（PR_REF）的内容；处理新增/删除/改名
  if ! FILES="$(timeout 20 grape git-repo pulls files --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out 2>/dev/null | python3 -c 'import json,sys
try: d=json.load(sys.stdin)
except Exception: sys.exit(1)
if isinstance(d,list): fs=d
elif isinstance(d,dict):
  v=d.get("data")
  if isinstance(v,list): fs=v
  elif isinstance(v,dict): fs=v.get("files") or []
  else: fs=d.get("files") or []
else: fs=[]
if not isinstance(fs,list) or not fs: sys.exit(1)
for x in fs:
  if not isinstance(x,dict): continue
  p=x.get("patch") or {}; nf=x.get("filename") or p.get("new_path") or ""
  print("\t".join(("1" if p.get("new_file") else "0", "1" if p.get("deleted_file") else "0", "1" if p.get("renamed_file") else "0", p.get("old_path") or nf, p.get("new_path") or nf, x.get("blob_id") or "-")))')"; then
    VERDICT=unverified; BLOCKED="files-unreadable"
  else
    BLOB_ANY=0; BLOB_MISMATCH=0; BLOB_ERR=""
    while IFS=$'\t' read -r is_new is_del is_ren op np b; do
      [ -n "$np" ] || continue
      BLOB_ANY=1
      if [ "$is_del" = 1 ]; then
        _content "$op" >/dev/null; rc=$?
        if [ "$rc" -eq 0 ]; then BLOB_MISMATCH=1; BLOCKED="$BLOCKED $op"
        elif [ "$rc" -ne 2 ]; then BLOB_ERR="read-failed:$op"; fi
      else
        s="$(_content "$np")"; rc=$?
        if [ "$rc" -eq 0 ]; then [ "$s" = "$b" ] || { BLOB_MISMATCH=1; BLOCKED="$BLOCKED $np"; }
        elif [ "$rc" -eq 2 ]; then BLOB_MISMATCH=1; BLOCKED="$BLOCKED $np"
        else BLOB_ERR="read-failed:$np"; fi
        if [ "$is_ren" = 1 ] && [ -z "$BLOB_ERR" ]; then
          _content "$op" >/dev/null; rc=$?
          if [ "$rc" -eq 0 ]; then BLOB_MISMATCH=1; BLOCKED="$BLOCKED $op"
          elif [ "$rc" -ne 2 ]; then BLOB_ERR="read-failed:$op"; fi
        fi
      fi
    done <<< "$FILES"
    if [ -n "$BLOB_ERR" ]; then VERDICT=unverified; BLOCKED="$BLOB_ERR"
    elif [ "$BLOB_MISMATCH" = 1 ]; then VERDICT=mismatch:blob
    elif [ "$BLOB_ANY" = 1 ]; then VERDICT=mismatch:head
    else VERDICT=unverified; BLOCKED="files-unreadable"
    fi
  fi
fi
# ④ 历史见证：仅当 REVIEW_HEAD 与 PR_HEAD 同源（同一 sha）时启用，禁止仅凭 REVIEW_HEAD 命中改判
[ "${VERDICT:-}" = "mismatch:blob" ] && [ "$REVIEW_HEAD" = "$PR_HEAD" ] && _in_history "$PR_HEAD" \
  && { VERDICT="equal(advanced)"; BLOCKED=""; }
# 兜底：仍未判定 → mismatch:head（判定域五值之一）
[ -n "${VERDICT:-}" ] || VERDICT="mismatch:head"
echo "VERDICT=$VERDICT${BLOCKED:+ blocked:${BLOCKED}}"
exit 0