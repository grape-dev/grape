#!/usr/bin/env python3
"""Lint an agent comment before posting: clean for humans, machine block hidden.

Rules:
  C1  no ``` / ~~~ fences (code blocks, JSON walls, diffs)
  C2  must contain a hidden block <!-- requirement:v1 | proj-plan | qa-verdict ... -->
      (unless --allow-missing)
  C3  visible text (hidden blocks stripped) <= 1200 chars
  C4  no shell transcript lines ($ , grape , python , python3 , pip , git , node , npx ,
      diff / +++ / @@ )
  C5  no inline backticked commands (`python3 -m ...`, `git diff ...`, `grape ...`)
  C6  no raw JSON pasted as prose (long brace blob containing ":" or "schema")
  C7  no <pre>/<code>/<script> tags (they survive markdown rendering)
  C8  every machine block that carries a known marker must hold parsable JSON

Usage: check_comment.py comment.md [--allow-missing]
Exit 0 = pass, 1 = findings.
"""
import json
import re
import sys

HIDDEN = re.compile(r"<!--.*?-->", re.S)
MARKERS = ("proj-plan", "qa-verdict", "rule-pending", "call-feedback:v1")
# requirement blocks are versioned (v1, v2, ...): match any revision, not just v1
MARKER_RE = re.compile(r"(requirement:v\d+|" + "|".join(re.escape(m) for m in MARKERS) + ")")
INLINE_CMD = re.compile(r"`[^`]*\b(python3?\s+-m|py_compile|pytest|git\s+(diff|status|log)|grape\s+[a-z-]+)[^`]*`")
RAW_JSON = re.compile(r"\{[^{}]{40,4000}\}", re.S)
FENCE = re.compile(r"```|~~~")
HTML_CODE = re.compile(r"<\s*(pre|code|script)\b", re.I)
CMD_PREFIXES = ("$ ", "grape ", "python ", "python3 ", "pip ", "git ", "node ", "npx ",
                "diff ", "+++ ", "--- ", "@@ ")


def _jsonish(blob):
    return ('":' in blob) or ('"schema"' in blob)


def _machine_block_error(block):
    """Return an error string when a marked block does not hold parsable JSON."""
    for marker in [MARKER_RE.search(block).group(1)] if MARKER_RE.search(block) else []:
        if marker in block:
            inner = block.split(marker, 1)[1]
            inner = inner.replace("-->", "").strip()
            inner = inner.lstrip(": \n\r\t")
            if not inner:
                return "block '%s' has no JSON body" % marker
            try:
                json.loads(inner)
            except Exception as e:
                return "block '%s' JSON does not parse (%s)" % (marker, str(e)[:60])
    return ""


def lint(text, allow_missing=False, limit=1200):
    f = []
    if FENCE.search(text):
        f.append(("C1", "评论里不允许代码块（JSON/命令/ diff）"))
    if HTML_CODE.search(text):
        f.append(("C7", "不要用 <pre>/<code> 包裹：渲染后照样露出来"))
    hidden = HIDDEN.findall(text)
    marked = [h for h in hidden if MARKER_RE.search(h)]
    if not allow_missing and not marked:
        f.append(("C2", "缺隐藏机读块（requirement/plan/verdict）"))
    for h in marked:
        err = _machine_block_error(h)
        if err:
            f.append(("C8", "机读块不可解析：%s" % err))
    visible = HIDDEN.sub("", text)
    if len(visible) > limit:
        f.append(("C3", "人类可读部分过长：%d > %d" % (len(visible), limit)))
    for ln in visible.splitlines():
        s = ln.strip()
        if s.startswith(CMD_PREFIXES):
            f.append(("C4", "不要贴命令/输出：%s" % s[:40]))
            break
    m = INLINE_CMD.search(visible)
    if m:
        f.append(("C5", "不要贴内联命令/代码：%s" % m.group(0)[:40]))
    bad_json_line = ""
    for m in RAW_JSON.finditer(visible):
        if _jsonish(m.group(0)):
            bad_json_line = m.group(0)[:40]
            break
    if not bad_json_line:
        for ln in visible.splitlines():
            s2 = ln.strip()
            if '"schema"' in s2 or s2.count('":') >= 2:
                bad_json_line = s2[:40]
                break
    if bad_json_line:
        f.append(("C6", "不要把 JSON 贴在正文：%s…（放隐藏块）" % bad_json_line))
    return f


def main(argv):
    if len(argv) < 2:
        print("usage: check_comment.py {comment.md} [--allow-missing] [--limit N]")
        return 2
    args = argv[1:]
    limit = 1200
    if "--limit" in args:
        i = args.index("--limit")
        try:
            limit = int(args[i + 1])
        except Exception:
            print("--limit needs an integer")
            return 2
        del args[i:i + 2]
    text = open(args[0], encoding="utf-8").read()
    findings = lint(text, "--allow-missing" in args, limit)
    for code, msg in findings:
        print("[%s] %s" % (code, msg))
    print("findings=%d" % len(findings))
    return 0 if not findings else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))