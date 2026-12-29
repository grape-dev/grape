# step6_post_comment.sh — qa-cli Step 6 评论发帖与发帖后复核（来源：references/qa-runbook.md L522-L570，正文逐字节迁出）
# 用途：发布审查报告评论、分类回执 id（数字 note_id canonical / hex 反查）、回读旁证；失败不得静默跳过
# 入参：$REPO_OWNER / $REPO_NAME / $PR_NUMBER / $ISSUE_NUMBER / $AGENT_NAME（runbook 环境与派生变量）；可选 --body-file <路径> 或 stdin，默认 $RUN/review-body.md
# 退出码：0=发布/复核流程执行完成；非 0=脚本自身异常（审查结论不得丢，落 Step 7 result_text/conclusion）
# 调用：bash skills/qa/code-quality/qa-cli/scripts/steps/step6_post_comment.sh --body-file "$RUN/review-body.md"
if [ -z "${RUN:-}" ]; then
  TMP="${TASK_TMPDIR:-${SESSION_DIR:-}}"; [ -n "$TMP" ] || TMP="$(mktemp -d)" || exit 1
  mkdir -p "$TMP" 2>/dev/null || TMP="$(mktemp -d)" || exit 1
  if command -v python3 >/dev/null 2>&1; then PYBIN=python3; elif command -v python >/dev/null 2>&1; then PYBIN=python; else PYBIN=""; fi
  if [ -n "$PYBIN" ]; then "$PYBIN" -c 'import os,sys; p=os.path.join(sys.argv[1], ".grape-write-probe.%d" % os.getpid()); open(p,"w").close(); os.remove(p)' "$TMP" >/dev/null 2>&1 || { TMP="$(mktemp -d)" || exit 1; }
  else PROBE="$TMP/.grape-write-probe.$$"; { ( : > "$PROBE" ) 2>/dev/null && unlink "$PROBE" 2>/dev/null; } || { TMP="$(mktemp -d)" || exit 1; }; fi
  RUN="$(mktemp -d "$TMP/run.XXXXXX")" || exit 1
fi
[ -d "$RUN" ] || { echo "前置检查未通过：RUN 目录不存在：${RUN:-（空）}" >&2; exit 1; }
BODY_FILE=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --body-file) [ "$#" -ge 2 ] || { echo "--body-file 需要文件路径" >&2; exit 2; }; BODY_FILE="$2"; shift 2 ;;
    --body-file=*) BODY_FILE="${1#*=}"; shift ;;
    *) echo "未知参数：$1" >&2; exit 2 ;;
  esac
done
if [ -z "$BODY_FILE" ]; then
  if [ -s "$RUN/review-body.md" ]; then
    BODY_FILE="$RUN/review-body.md"
  elif [ ! -t 0 ]; then
    BODY_FILE="$RUN/qa-review-body.$$.md"
    cat > "$BODY_FILE"
  else
    echo "前置检查未通过：未提供审查正文（--body-file / stdin / $RUN/review-body.md）" >&2
    exit 1
  fi
fi
[ -s "$BODY_FILE" ] || { echo "前置检查未通过：审查正文为空（$BODY_FILE）" >&2; exit 1; }
[ -n "${AGENT_NAME:-}" ] || { echo "前置检查未通过：AGENT_NAME 未设置" >&2; exit 1; }
BODY="$(cat "$BODY_FILE")"
case "$BODY" in
  "[$AGENT_NAME]"*) ;;
  *) echo "前置检查未通过：审查正文未以 [$AGENT_NAME] 开头" >&2; exit 1 ;;
esac
python3 -c 'import json,sys; body=open(sys.argv[1],encoding="utf-8").read(); open(sys.argv[2],"w",encoding="utf-8").write(json.dumps({"body":body},ensure_ascii=False))' \
  "$BODY_FILE" "$RUN/qa-comment-payload.json"
grape git-repo pulls comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" \
  --json @"$RUN/qa-comment-payload.json" --json-out > "$RUN/qa-comment-created.json"
ID_INFO="$(python3 -c 'import json,re,sys; d=json.load(open(sys.argv[1])); e=d.get("data") if isinstance(d.get("data"),dict) else {}; vs=[str(o.get(k)).strip() for o in (e,d) for k in ("note_id","id") if o.get(k) is not None and not isinstance(o.get(k),bool)]; v=next((x for x in vs if x.isdigit() or re.fullmatch(r"[0-9a-fA-F]{32}|[0-9a-fA-F]{40}",x)), ""); print("%s %s"%(v,"numeric" if v.isdigit() else "hex")) if v else print("MISSING missing")' "$RUN/qa-comment-created.json")"
set -- $ID_INFO
COMMENT_ID="${1:-MISSING}"; ID_KIND="${2:-missing}"
echo "comment_id=${COMMENT_ID} id_kind=${ID_KIND}"
if [ "${ID_KIND}" = "hex" ]; then
  grape git-repo pulls comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out > "$RUN/qa-comments.json"
  python3 - "$RUN/qa-comments.json" "$RUN/qa-comment-payload.json" <<'PY'
import hashlib, json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
def items_of(x):
    if isinstance(x, list): return x
    if not isinstance(x, dict): return []
    for k in ("comments", "items", "list", "records"):
        if isinstance(x.get(k), list): return x[k]
    y = x.get("data")
    if isinstance(y, list): return y
    if isinstance(y, dict):
        for k in ("comments", "items", "list", "records"):
            if isinstance(y.get(k), list): return y[k]
    return []
body = json.load(open(sys.argv[2], encoding="utf-8")).get("body", "")
fp = lambda s: hashlib.sha256((s or "").strip().encode("utf-8")).hexdigest()
hits = [c for c in items_of(d) if isinstance(c, dict) and fp(c.get("body")) == fp(body)]
hits.sort(key=lambda c: c.get("created_at") or "", reverse=True)
if hits:
    c = hits[0]
    print("note_id=%s matched_by=body-fp created_at=%s [degraded:comment-id-hex]" % (c.get("note_id") or c.get("id"), c.get("created_at") or "-"))
else:
    print("note_id=MISSING matched_by=body-fp created_at=- [degraded:comment-id-hex]（窗口内未反查到 → 不判失败、不重发；Issue 侧可 issues comments get --comment_id 单条回读）")
PY
fi
grape git-repo issues get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out