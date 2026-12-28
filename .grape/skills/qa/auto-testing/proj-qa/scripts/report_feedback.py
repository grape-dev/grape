#!/usr/bin/env python3
"""Write a [call_feedback] issue when a skill run fails (skill-level defect only).

Usage:
  report_feedback.py --scene {name} --skill {skill} --severity stability \
      --phenomenon "…" --repro "…" --expected "…" --actual "…" \
      [--repo owner/repo] [--dry-run]

Rules (from the scene spec):
- title prefix [call_feedback]; body names scene + skill + phenomenon + repro + expected vs actual;
- only blocking / severe / stability / authenticity; suggestions are NOT filed;
- one open feedback per (skill, phenomenon-prefix); duplicates are skipped;
- label 场景自进化 is applied via the git-repo API (session token); if that is 403 the body
  carries `标签：场景自进化` and the script reports label_pending.

Exit 0 = created or duplicate; 2 = error; 3 = dry-run.
"""
import argparse
import json
import os
import subprocess
import sys

LEVELS = {"blocking", "severe", "stability", "authenticity"}
PREFIX = "[call_feedback]"


def grape(args, timeout=90):
    r = subprocess.run(["grape", "--timeout", str(timeout)] + args,
                       capture_output=True, text=True)
    return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()


def title_for(skill, phenomenon):
    short = "".join(phenomenon.split())[:40]
    return "%s %s %s" % (PREFIX, skill, short)


def body_for(a):
    return (
        "## 场景自进化反馈\n\n"
        "- 场景：%s\n- 发出 skill：%s\n- 严重度：%s\n"
        "- 标签：场景自进化\n\n"
        "## 现象\n%s\n\n## 复现\n%s\n\n## 期望 vs 实际\n- 期望：%s\n- 实际：%s\n\n"
        "## 范围\n仅限该 skill 自身问题；不含业务需求与建议级改进。\n\n"
        "<!-- call-feedback:v1 -->\n" % (a.scene, a.skill, a.severity, a.phenomenon,
                                        a.repro, a.expected, a.actual)
    )


def find_duplicate(repo, skill, phenomenon):
    owner, name = repo.split("/", 1)
    rc, out, err = grape(["issues", "list", "--owner", owner, "--repo", name,
                          "--per_page", "100", "--json-out"])
    if rc != 0:
        return None, err or out
    try:
        d = json.loads(out)
    except Exception:
        return None, "list not json"
    items = d if isinstance(d, list) else (d.get("issues") or [])
    head = "".join(phenomenon.split())[:20]
    for it in items:
        t = it.get("title") or ""
        st = (it.get("state") or it.get("status") or "").lower()
        if t.startswith(PREFIX) and skill in t and head in t and st not in ("closed", "completed", "cancelled"):
            return it, ""
    return None, ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--scene", required=True)
    ap.add_argument("--skill", required=True)
    ap.add_argument("--severity", required=True, choices=sorted(LEVELS))
    ap.add_argument("--phenomenon", required=True)
    ap.add_argument("--repro", default="见本单评论/运行日志")
    ap.add_argument("--expected", required=True)
    ap.add_argument("--actual", required=True)
    ap.add_argument("--repo", default=os.environ.get("REPO_FULL_NAME", ""))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if not a.repo:
        print("ERROR: 缺 --repo / REPO_FULL_NAME")
        return 2

    payload = {"title": title_for(a.skill, a.phenomenon),
               "description": body_for(a)}
    if a.dry_run:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 3

    dup, err = find_duplicate(a.repo, a.skill, a.phenomenon)
    if dup:
        print("DUPLICATE #%s %s" % (dup.get("number"), dup.get("title")))
        return 0

    p = os.path.join(os.environ.get("TMPDIR", "."), "call_feedback.json")
    open(p, "w", encoding="utf-8").write(json.dumps(payload, ensure_ascii=False))
    owner, name = a.repo.split("/", 1)
    rc, out, err = grape(["issues", "create", "--owner", owner, "--repo", name,
                          "--json", "@" + p, "--json-out"])
    try:
        os.remove(p)
    except OSError:
        pass
    if rc != 0:
        print("ERROR: %s" % (err or out))
        return 2
    try:
        num = json.loads(out).get("issue_number")
    except Exception:
        print("CREATED_UNPARSED: %s" % out[:120])
        return 0
    print("CREATED #%s" % num)

    # 标签（session-only）；失败不阻断，正文已带标签说明
    rc2, out2, err2 = grape(["git-repo", "issues", "update", "--owner", owner,
                             "--repo", name, "--number", str(num),
                             "--json", '{"labels":"场景自进化"}', "--json-out"])
    if rc2 == 0:
        print("LABELED 场景自进化")
    else:
        print("LABEL_PENDING (正文已注明标签；session 凭据不足)")
    return 0


if __name__ == "__main__":
    sys.exit(main())