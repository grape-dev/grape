#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

PREFIX = {"coding": "[Coding Agent]", "qa": "[QA Agent]", "issue": "[Issue Agent]", "vod": "[VOD Agent]", "sre": "[SRE Agent]"}
AGENT = os.environ.get("GC_AGENT", "coding")

def comment_prefix():
    name = (os.environ.get("AGENT_NAME") or "").strip()
    if name:
        return "[" + name.strip("[]") + "]"
    return PREFIX.get(AGENT, "[Coding Agent]")

def env(name, default=""):
    return (os.environ.get(name) or default).strip()

def repo_parts():
    full = env("REPO_FULL_NAME")
    full = re.sub(r"^(gitcode:|github:|gitlab:)", "", full)
    owner = env("REPO_OWNER")
    name = env("REPO_NAME")
    if "/" in full:
        o, _, n = full.partition("/")
        if o and n and "/" not in n:
            return o, n, "REPO_FULL_NAME"
    if owner and name:
        return owner, name, "REPO_OWNER/REPO_NAME"
    return owner, name, "unresolved"

def base_ctx():
    owner, name, src = repo_parts()
    if not owner or not name:
        fail(1, "仓库标识不可解析：REPO_FULL_NAME 与 REPO_OWNER/REPO_NAME 均无效")
    return {
        "owner": owner,
        "repo": name,
        "source": src,
        "issue": env("ISSUE_NUMBER"),
        "pr": env("PR_NUMBER"),
        "branch": env("GRAPE_WORK_BRANCH") or env("WORK_BRANCH"),
        "scene": env("GRAPE_SCENE_ID"),
        "account": env("ACCOUNT"),
        "bot": env("BOT_USERNAME"),
        "issue_id": env("GRAPE_ISSUE_ID"),
    }

def fail(code, msg, extra=None):
    out = {"ok": False, "code": code, "error": msg}
    if extra:
        out["detail"] = extra
    print(json.dumps(out, ensure_ascii=False))
    sys.exit(code)

def ok(data):
    data = dict(data or {})
    data["ok"] = True
    print(json.dumps(data, ensure_ascii=False))

def grape(args, parse=True):
    exe = shutil.which("grape") or "grape"
    p = subprocess.run([exe, "--timeout", "90"] + args,
                       stdin=subprocess.DEVNULL, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    out = (p.stdout or "").strip()
    err = (p.stderr or "").strip()
    blob = (out + "\n" + err).strip()
    if p.returncode != 0:
        code = 5
        low = blob.lower()
        if "403" in blob or "unavailable" in low and "permission" in low:
            code = 2
        if "409" in blob:
            code = 4
        if "404" in blob:
            code = 3
        return code, {"_error": blob[:800]}
    if not parse:
        return 0, out
    try:
        return 0, json.loads(out)
    except Exception:
        m = re.search(r"(\{.*\}|\[.*\])", out, re.S)
        if m:
            try:
                return 0, json.loads(m.group(1))
            except Exception:
                pass
        return 1, {"_error": "unparsable: " + out[:300]}

def write_tmp(name, payload):
    d = env("TASK_TMPDIR") or tempfile.gettempdir()
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        d = tempfile.gettempdir()
    path = os.path.join(d, name)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    return path

def cmd_ctx(_a):
    ctx = base_ctx()
    ctx["branch_ok"] = bool(ctx["branch"])
    ctx["scene_ok"] = bool(ctx["scene"])
    if not ctx["branch"]:
        ctx["warn"] = "GRAPE_WORK_BRANCH 未注入，PR base 需显式给 --base"
    ok(ctx)

def cmd_issue(a):
    c = base_ctx()
    num = a.number or c["issue"]
    if not num:
        fail(1, "缺 issue 编号（--number 或 ISSUE_NUMBER）")
    rc, detail = grape(["issues", "detail", "--owner", c["owner"], "--repo", c["repo"],
                        "--number", str(num), "--json-out"])
    if rc:
        fail(rc, "issues detail 失败", detail)
    comments = []
    rc2, cl = grape(["git-repo", "issues", "comments", "list", "--owner", c["owner"],
                     "--repo", c["repo"], "--number", str(num), "--json-out"])
    if rc2 == 0:
        comments = cl if isinstance(cl, list) else (cl.get("comments") or cl.get("items") or [])
    ok({"issue": num, "detail": detail, "comments": comments})

def post_comment(kind, body, number):
    c = base_ctx()
    if not body.strip():
        fail(1, "评论正文为空")
    p = comment_prefix()
    first = body.lstrip().splitlines()[0] if body.strip() else ""
    if not re.match(r"^\[[^\]]+\]\s", first):
        body = p + " " + body.lstrip()
    tmp = write_tmp("gc-comment.json", {"body": body})
    if kind == "pr":
        rc, out = grape(["git-repo", "pulls", "comments", "create", "--owner", c["owner"],
                         "--repo", c["repo"], "--number", str(number), "--json", "@" + tmp, "--json-out"])
    else:
        rc, out = grape(["git-repo", "issues", "comments", "create", "--owner", c["owner"],
                         "--repo", c["repo"], "--number", str(number), "--json", "@" + tmp, "--json-out"])
    if rc:
        fail(rc, "评论发布失败", out)
    cid = out.get("id") if isinstance(out, dict) else None
    ok({"kind": kind, "number": number, "comment_id": cid})

def cmd_comment(a):
    c = base_ctx()
    if a.issue:
        post_comment("issue", a.body_text, a.issue or c["issue"])
    elif a.pr:
        post_comment("pr", a.body_text, a.pr or c["pr"])
    else:
        fail(1, "需指定 --issue 或 --pr")

def cmd_pr_create(a):
    c = base_ctx()
    base = a.base or c["branch"]
    head = a.head or ("feat/issue-" + c["issue"] if c["issue"] else "")
    if not head:
        fail(1, "缺 head 分支（--head 或 ISSUE_NUMBER）")
    if not base:
        fail(1, "缺 base 分支（--base 或 GRAPE_WORK_BRANCH）")
    payload = {"title": a.title or ("feat: " + head), "head": head, "base": base, "body": a.body_text or ""}
    if a.related:
        payload["related_issue_nums"] = [int(x) for x in re.findall(r"\d+", a.related)]
        payload["auto_close_issues"] = True
    tmp = write_tmp("gc-pr.json", payload)
    rc, out = grape(["git-repo", "pulls", "create", "--owner", c["owner"], "--repo", c["repo"],
                     "--json", "@" + tmp, "--json-out"])
    if rc:
        fail(rc, "建 PR 失败", out)
    num = out.get("number") or out.get("id")
    rc2, back = grape(["git-repo", "pulls", "get", "--owner", c["owner"], "--repo", c["repo"],
                       "--number", str(num), "--json-out"])
    state = (back or {}).get("state") if isinstance(back, dict) else None
    ok({"number": num, "state": state, "head": head, "base": base,
        "readback_ok": bool(num and state)})

def cmd_pr_get(a):
    c = base_ctx()
    num = a.number or c["pr"]
    if not num:
        fail(1, "缺 PR 编号")
    rc, out = grape(["git-repo", "pulls", "get", "--owner", c["owner"], "--repo", c["repo"],
                     "--number", str(num), "--json-out"])
    if rc:
        fail(rc, "取 PR 失败", out)
    ok({"pr": num, "state": out.get("state"), "merged": bool(out.get("merged")) if isinstance(out, dict) else None,
        "files": len(out.get("files") or []) if isinstance(out, dict) else None})

def scene_nodes(scene_id, owner, repo):
    primary = ["scenes", "detail", "--scene_id", scene_id, "--repo", owner + "/" + repo]
    fallback = ["scenes", "detail", "--scene_id", scene_id]
    rc, out = grape(primary + ["--json-out"])
    if rc == 3:
        time.sleep(1)
        rc, out = grape(primary + ["--json-out"])
    if rc == 0 and isinstance(out, dict):
        nodes = out.get("nodes") or []
        if nodes:
            return {(n.get("tag") or n.get("id") or "").lower(): n for n in nodes}
        return None
    if rc != 3:
        rc, out = grape(fallback + ["--json-out"])
        if rc == 0 and isinstance(out, dict):
            nodes = out.get("nodes") or []
            if nodes:
                return {(n.get("tag") or n.get("id") or "").lower(): n for n in nodes}
    return None

def cmd_handoff(a):
    c = base_ctx()
    target = (a.to or "").lower()
    if target not in ("issue", "coding", "qa", "sre", "vod"):
        fail(1, "目标节点必须是 issue/coding/qa/sre/vod 之一")
    if c["scene"]:
        nodes = scene_nodes(c["scene"], c["owner"], c["repo"])
        if nodes is None:
            fail(3, "场景不可解析，阻断 A2A 交办", {"scene": c["scene"], "to": target})
        if target not in nodes:
            fail(3, "目标节点不在场景节点集合内，阻断 A2A 交办",
                 {"scene": c["scene"], "to": target, "nodes": sorted(nodes)})
        n = nodes[target]
        if n.get("resolvable") is False or (n.get("scope_check") or {}).get("ok") is False:
            fail(3, "目标节点标记不可解析或 scope 不匹配，阻断 A2A 交办",
                 {"scene": c["scene"], "to": target, "resolvable": n.get("resolvable"),
                  "scope_check": n.get("scope_check")})
    if not c["issue"]:
        fail(1, "A2A 交办必须带 issue_number（ISSUE_NUMBER 缺失）")
    payload = {
        "agent": target,
        "payload": {
            "repository": c["owner"] + "/" + c["repo"],
            "account": c["account"],
            "issue_number": int(re.sub(r"\D", "", c["issue"]) or 0),
            "pr_number": int(re.sub(r"\D", "", c["pr"]) or 0) if c["pr"] else 0,
            "context": a.context or "",
        },
    }
    tmp = write_tmp("gc-handoff.json", payload)
    rc, out = grape(["a2a", "handoff", "--json", "@" + tmp, "--json-out"])
    if rc:
        fail(rc, "A2A 交办失败（原因见 detail）", out)
    ok({"to": target, "dispatch": out if isinstance(out, dict) else {"raw": out}})

def cmd_done(a):
    actions = [x.strip() for x in re.split(r"[;\n]+", a.actions or "") if x.strip()]
    artifacts = [x.strip() for x in re.split(r"[;\n]+", a.artifacts or "") if x.strip()]
    payload = {
        "result_text": a.result or "本轮处理完成。",
        "next_step": a.next or "done",
        "actions": actions,
        "artifacts": artifacts,
        "conclusion": a.conclusion or a.result or "完成",
        "issue_summary": a.summary or a.result or "完成",
    }
    tmp = write_tmp("gc-done.json", payload)
    rc, out = grape(["tasks", "complete", "--json", "@" + tmp, "--json-out"])
    if rc:
        fail(rc, "tasks complete 失败", out)
    ok({"next_step": payload["next_step"], "resp": out if isinstance(out, dict) else {"raw": out}})

def run_shell(cmd):
    p = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()

def cmd_test(a):
    if not a.cmd:
        fail(1, "缺 --cmd")
    rc, out = run_shell(a.cmd)
    tail = "\n".join(out.splitlines()[-15:])
    if rc != 0 and a.allow_empty:
        ok({"cmd": a.cmd, "rc": rc, "tail": tail, "degraded": True})
    print(json.dumps({"ok": rc == 0, "cmd": a.cmd, "rc": rc, "tail": tail}, ensure_ascii=False))
    sys.exit(0 if rc == 0 else 6)

MUTATORS = [
    (r"==", "!="),
    (r"!=", "=="),
    (r"<=", "<"),
    (r">=", ">"),
    (r"\band\b", "or"),
    (r"\bor\b", "and"),
    (r"\bTrue\b", "False"),
    (r"\bFalse\b", "True"),
]

def mutate_line(line):
    for pat, rep in MUTATORS:
        if re.search(pat, line):
            return re.sub(pat, rep, line, count=1)
    m = re.search(r"(?<![\w.])(\d+)(?![\w.])", line)
    if m:
        v = int(m.group(1))
        return line[:m.start(1)] + str(v + 1) + line[m.end(1):]
    if line.strip():
        return ""
    return None

def cmd_mutate(a):
    if not (a.file and a.line and a.test):
        fail(1, "需 --file --line --test")
    path = a.file
    if not os.path.isfile(path):
        fail(1, "文件不存在：" + path)
    lines = open(path, encoding="utf-8").read().splitlines(keepends=True)
    idx = a.line - 1
    if idx < 0 or idx >= len(lines):
        fail(1, "行号越界")
    original = lines[idx]
    mutated = mutate_line(original.rstrip("\n"))
    if mutated is None or mutated == original.rstrip("\n"):
        fail(1, "该行无法构造变异，换个关键行（含比较/布尔/数字）")
    backup = path + ".gc-bak"
    shutil.copyfile(path, backup)
    try:
        lines[idx] = mutated + ("\n" if original.endswith("\n") else "")
        open(path, "w", encoding="utf-8").write("".join(lines))
        rc_bad, out_bad = run_shell(a.test)
        open(path, "w", encoding="utf-8").write("".join(
            [original if i == idx else l for i, l in enumerate(open(backup, encoding="utf-8").read().splitlines(keepends=True))]))
        rc_good, out_good = run_shell(a.test)
    finally:
        if os.path.exists(backup):
            shutil.copyfile(backup, path)
            os.remove(backup)
    verdict = "PASS"
    if rc_bad == 0:
        verdict = "WEAK"
    elif rc_good != 0:
        verdict = "BROKEN"
    print(json.dumps({
        "ok": verdict == "PASS", "verdict": verdict,
        "file": path, "line": a.line, "mutated": mutated, "original": original.rstrip("\n"),
        "rc_after_mutation": rc_bad, "rc_after_restore": rc_good,
        "tail_after_mutation": "\n".join(out_bad.splitlines()[-6:]),
    }, ensure_ascii=False))
    sys.exit(0 if verdict == "PASS" else 6)

def main():
    ap = argparse.ArgumentParser(prog="gc")
    sub = ap.add_subparsers(dest="verb")
    sub.add_parser("ctx")
    p = sub.add_parser("issue"); p.add_argument("--number", default="")
    p = sub.add_parser("comment")
    p.add_argument("--issue", default=""); p.add_argument("--pr", default="")
    p.add_argument("--file", dest="body_text", default="")
    p.add_argument("--text", dest="body_text2", default="")
    p = sub.add_parser("pr-create")
    p.add_argument("--title", default=""); p.add_argument("--body-file", dest="body_text", default="")
    p.add_argument("--head", default=""); p.add_argument("--base", default=""); p.add_argument("--related", default="")
    p = sub.add_parser("pr-get"); p.add_argument("--number", default="")
    p = sub.add_parser("handoff")
    p.add_argument("--to", required=True); p.add_argument("--context-file", dest="context", default="")
    p = sub.add_parser("done")
    for f in ("result", "next", "actions", "artifacts", "conclusion", "summary"):
        p.add_argument("--" + f, default="")
    p = sub.add_parser("test")
    p.add_argument("--cmd", default=""); p.add_argument("--allow-empty", action="store_true")
    p = sub.add_parser("mutate")
    p.add_argument("--file", default=""); p.add_argument("--line", type=int, default=0); p.add_argument("--test", default="")
    a = ap.parse_args()
    handlers = {
        "ctx": cmd_ctx, "issue": cmd_issue, "comment": cmd_comment, "pr-create": cmd_pr_create,
        "pr-get": cmd_pr_get, "handoff": cmd_handoff, "done": cmd_done, "test": cmd_test, "mutate": cmd_mutate,
    }
    if a.verb not in handlers:
        ap.print_help()
        sys.exit(1)
    if a.verb == "comment":
        a.body_text = a.body_text or ""
        if a.body_text and not os.path.isfile(a.body_text):
            pass
        elif a.body_text and os.path.isfile(a.body_text):
            a.body_text = open(a.body_text, encoding="utf-8").read()
        elif getattr(a, "body_text2", ""):
            a.body_text = a.body_text2
    if a.verb == "pr-create" and a.body_text and os.path.isfile(a.body_text):
        a.body_text = open(a.body_text, encoding="utf-8").read()
    if a.verb == "handoff" and a.context and os.path.isfile(a.context):
        a.context = open(a.context, encoding="utf-8").read()
    handlers[a.verb](a)

if __name__ == "__main__":
    main()