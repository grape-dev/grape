#!/usr/bin/env python3
"""scene.json 静态校验 S1-S4（阻断）+ S5 提示。用法: check_scene_json.py {scene.json}

S5（nodes[].skill_id 为空）只作提示，不计入 findings：仓库既有 scene.json 一律不写该字段，
回填发生在 sre 发布阶段，静态门不能据此把按仓约定产出的资产判不通过。
"""
import json
import re
import sys

ROLES = {"vod", "issue", "coding", "qa", "sre", "chat"}
NAME_RE = re.compile(r"^[a-z0-9-]+$")


def validate(d):
    f = []
    if not isinstance(d, dict):
        return [("S0", "root must be object")]
    name = d.get("name") or ""
    if not NAME_RE.match(name):
        f.append(("S1", "name must match [a-z0-9-]+"))
    for k in ("display_name", "description"):
        if not (d.get(k) or "").strip():
            f.append(("S1", "%s required" % k))
    nodes = d.get("nodes")
    if not isinstance(nodes, list) or not (1 <= len(nodes) <= 6):
        f.append(("S2", "nodes must be 1..6"))
        nodes = nodes if isinstance(nodes, list) else []
    seen = []
    for i, n in enumerate(nodes, 1):
        if not isinstance(n, dict):
            f.append(("S2", "nodes[%d] object" % i)); continue
        r = n.get("id") or n.get("role")
        if r not in ROLES:
            f.append(("S2", "nodes[%d].id %r invalid" % (i, r)))
        elif r in seen:
            f.append(("S2", "duplicate %r" % r))
        else:
            seen.append(r)
        if not (n.get("skill") or "").strip():
            f.append(("S3", "nodes[%d].skill required" % i))
        sid = n.get("skill_id")
        if sid is not None and (not isinstance(sid, int) or sid <= 0):
            f.append(("S3", "nodes[%d].skill_id must be positive int or null" % i))
    roles = seen
    for i, n in enumerate(nodes, 1):
        if not isinstance(n, dict):
            continue
        nxt = n.get("next")
        if (nxt or "done") != "done" and nxt not in roles:
            f.append(("S4", "nodes[%d].next %r unresolved" % (i, nxt)))
    if nodes and isinstance(nodes[-1], dict) and nodes[-1].get("handoff") != "complete":
        f.append(("S4", "last node handoff must be complete"))
    idx = {(n.get("id") or n.get("role")): n.get("next") for n in nodes if isinstance(n, dict)}
    for s in idx:
        cur, w = s, set()
        while isinstance(cur, str) and cur in idx:
            if cur in w:
                f.append(("S4", "cycle at %r" % s)); break
            w.add(cur); cur = idx[cur]
    notes = []
    for i, n in enumerate(nodes, 1):
        if isinstance(n, dict) and n.get("skill_id") is None:
            notes.append("nodes[%d] skill_id null (sre backfills before publish; repo assets omit it)"
                         % i)
    return f, notes


def main(path):
    d = json.load(open(path, encoding="utf-8"))
    fs, notes = validate(d)
    for r, m in fs:
        print("[%s] %s" % (r, m))
    for m in notes:
        print("[S5-note] %s" % m)
    print("findings=%d notes=%d" % (len(fs), len(notes)))
    return 0 if not fs else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "scenes/x/scene.json"))