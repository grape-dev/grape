#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Check whether THIS scene carries the platform variables the work needs.

Why: building a platform scene, publishing it, or writing推荐规则 needs a
user-level API key injected as a scene variable (``TOKEN``; ``GRAPE_*`` is a
reserved namespace so the injectable carrier cannot be named that). A scene
without it can still produce repository assets (scene definition + skill packs
+ PR) but must NOT promise a live platform scene. VOD therefore treats a
missing variable as a human review point, not a silent failure.

Usage:
  check_scene_variables.py --scene-id {id} --repo owner/repo
                           [--require TOKEN,OTHER] [--json-out]

Exit codes: 0 = all required variables present, 3 = missing (human gate),
1 = could not read the scene (CLI/credential error).
"""
import argparse
import json
import os
import subprocess
import sys

GRAPE_BIN = os.environ.get("GRAPE_BIN") or "grape"
DEFAULT_REQUIRED = ("TOKEN",)
ADVICE = ("当前场景中未配置平台变量，用户可以补充相关变量，"
          "否则本次只能输出仓库 skill，再由用户组合为相关场景。")


def child_env():
    env = dict(os.environ)
    if not (env.get("GRAPE_API_TOKEN") or "").strip():
        for carrier in ("TOKEN", "VODTOKEN"):
            if (env.get(carrier) or "").strip():
                env["GRAPE_API_TOKEN"] = env[carrier]
                break
    return env


def grape(args, timeout=90):
    cmd = [GRAPE_BIN] + list(args) + ["--json-out"]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace", env=child_env())
    except FileNotFoundError:
        return 127, {"error": "grape CLI not found (install grape or set GRAPE_BIN)"}
    except subprocess.TimeoutExpired:
        return 124, {"error": "timeout after %ss" % timeout}
    out = (p.stdout or "").strip()
    data = {}
    if out:
        try:
            data = json.loads(out)
        except Exception:
            data = {"raw": out[:300]}
    if p.returncode != 0 and not data:
        data = {"error": (p.stderr or "").strip()[:300] or "exit %s" % p.returncode}
    return p.returncode, data


def check(scene_id, repo, required=DEFAULT_REQUIRED):
    rec = {"schema": "scene-variables-check/v1", "scene_id": scene_id, "repo": repo,
           "required": list(required), "configured": [], "missing": [],
           "ok": False, "advice": "", "findings": []}
    if not scene_id:
        rec["findings"].append({"code": "V0", "msg": "GRAPE_SCENE_ID is empty"})
        return rec
    if not repo:
        rec["findings"].append({"code": "V0", "msg": "repo is empty"})
        return rec

    code, data = grape(["scenes", "advanced", "options", "get",
                        "--scene_id", scene_id, "--repo", repo])
    if code != 0:
        rec["findings"].append({"code": "V1", "msg": "advanced options get failed (exit %s)" % code,
                                "resp": data})
        return rec

    fields = {f.get("name"): f for f in ((data or {}).get("custom_fields") or [])
              if isinstance(f, dict)}
    for name in required:
        row = fields.get(name) or {}
        if row and row.get("has_value"):
            rec["configured"].append({"name": name, "is_secret": bool(row.get("is_secret")),
                                      "scope": row.get("scope")})
        else:
            rec["missing"].append({"name": name,
                                   "present": bool(row),
                                   "reason": "not declared" if not row else "has_value is false"})
    rec["ok"] = not rec["missing"]
    if not rec["ok"]:
        rec["advice"] = ADVICE
    rec["work_branch"] = (data or {}).get("work_branch")
    return rec


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--scene-id", default=os.environ.get("GRAPE_SCENE_ID", ""))
    ap.add_argument("--repo", default=os.environ.get("REPO_FULL_NAME", ""))
    ap.add_argument("--require", default=",".join(DEFAULT_REQUIRED))
    ap.add_argument("--json-out", action="store_true")
    a = ap.parse_args(argv)
    required = tuple(x.strip() for x in a.require.split(",") if x.strip())
    rec = check(a.scene_id, a.repo, required or DEFAULT_REQUIRED)
    print(json.dumps(rec, ensure_ascii=False, indent=2))
    if rec.get("findings"):
        return 1
    return 0 if rec["ok"] else 3


if __name__ == "__main__":
    sys.exit(main())
