#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Deterministic gate for `.scene-build/preview.json` before qa runs any E2E.

qa must run its end-to-end cases against the PREVIEW instance that the build
station produced (the formal scene does not exist yet - it is the release
station's job). This gate makes sure the evidence file is real, complete and
usable, so qa never fabricates or guesses a scene_id.

Checks (all deterministic, no network):
  V1 schema == scene-preview/v1
  V2 status == ready
  V3 e2e_ready == true
  V4 scene_id non-empty
  V5 preview_name present and carries the -preview suffix
  V6 nodes non-empty
  V7 every node resolvable == true and scope_ok == true
  V8 --repo matches the recorded repo (when passed)

Usage:
  check_preview.py --preview .scene-build/preview.json [--repo owner/repo] [--json-out]

Exit 0 = PASS (no finding), 1 = FAIL, 2 = file unreadable.
"""
import argparse
import json
import sys

SCHEMA = "scene-preview/v1"


def check(rec, repo=""):
    findings = []

    def add(code, msg):
        findings.append({"code": code, "msg": msg})

    if not isinstance(rec, dict):
        add("V1", "preview.json is not an object")
        return findings
    if rec.get("schema") != SCHEMA:
        add("V1", "schema is %r, expect %r" % (rec.get("schema"), SCHEMA))
    if rec.get("status") != "ready":
        add("V2", "status is %r, expect 'ready'" % (rec.get("status"),))
    if rec.get("e2e_ready") is not True:
        add("V3", "e2e_ready is not true")
    if not (rec.get("scene_id") or "").strip():
        add("V4", "scene_id is empty")
    pname = (rec.get("preview_name") or "").strip()
    if not pname:
        add("V5", "preview_name is empty")
    elif "-preview" not in pname:
        add("V5", "preview_name %r lacks the -preview suffix" % pname)
    nodes = rec.get("nodes") or []
    if not nodes:
        add("V6", "nodes is empty (no readback evidence)")
    for n in nodes:
        if not isinstance(n, dict):
            add("V7", "node entry is not an object: %r" % (n,))
            continue
        if n.get("resolvable") is not True:
            add("V7", "node %s resolvable != true" % n.get("id"))
        if n.get("scope_ok") is not True:
            add("V7", "node %s scope_ok != true" % n.get("id"))
    if repo and (rec.get("repo") or "") and rec.get("repo") != repo:
        add("V8", "repo is %r, expect %r" % (rec.get("repo"), repo))
    return findings


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--preview", default=".scene-build/preview.json")
    ap.add_argument("--repo", default="")
    ap.add_argument("--json-out", action="store_true")
    a = ap.parse_args(argv)
    try:
        rec = json.load(open(a.preview, encoding="utf-8"))
    except FileNotFoundError:
        print(json.dumps({"ok": False, "findings": [{"code": "V0", "msg": "preview.json not found: %s"
                                                     % a.preview}]}, ensure_ascii=False, indent=2))
        return 2
    except Exception as e:
        print(json.dumps({"ok": False, "findings": [{"code": "V0", "msg": "unreadable: %s" % e}]},
                         ensure_ascii=False, indent=2))
        return 2
    findings = check(rec, a.repo)
    print(json.dumps({"ok": not findings, "findings": findings,
                      "scene_id": rec.get("scene_id", ""),
                      "preview_name": rec.get("preview_name", "")},
                     ensure_ascii=False, indent=2))
    return 0 if not findings else 1


if __name__ == "__main__":
    sys.exit(main())