#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Park an issue at a human review point (awaiting_input / pending_review).

Platform facts this encodes (verified against grape 0.3.x CLI help):

* ``issues awaiting-input`` / ``pending-review`` / ``review-pass`` are
  **session-token only** (``tk_``) - that is the token a pipeline station gets
  (``GRAPE_SESSION_TOKEN`` / ``GRAPE_AUTH_FILE``), so a station can declare the
  state semantically and the platform writes the clarification text into the
  task conversation + a Feishu card.
* With a user API key (``grape_`` / ``GRAPE_API_TOKEN``) those endpoints answer
  403, so the fallback is ``issues status {"status": "awaiting_input"}``.
* A **comment posted after the state change resets ``pending_review`` back to
  ``active``** (documented in the official qa-cli). Therefore: comment first,
  then park, then read back - and re-park once if the readback shows active.

Usage:
  park_for_review.py --issue-id {id} --repo owner/repo --number {n}
                     --kind awaiting|pending --reason "..." \
                     [--questions "..."] [--references "..."] [--review-points "..."]
                     [--dry-run] [--json-out]

Exit 0 = parked (or dry-run), 1 = not parked (403 on both paths, or readback
drift after the retry).
"""
import argparse
import json
import os
import subprocess
import sys

GRAPE_BIN = os.environ.get("GRAPE_BIN") or "grape"
EXPECT = {"awaiting": {"awaiting_input", "awaiting-input"},
          "pending": {"pending_review", "pending-review"}}


def child_env():
    env = dict(os.environ)
    if not (env.get("GRAPE_API_TOKEN") or "").strip():
        for carrier in ("TOKEN", "VODTOKEN"):
            if (env.get(carrier) or "").strip():
                env["GRAPE_API_TOKEN"] = env[carrier]
                break
    return env


def session_token_present():
    if (os.environ.get("GRAPE_SESSION_TOKEN") or "").strip():
        return True
    path = (os.environ.get("GRAPE_AUTH_FILE") or "").strip()
    if path and os.path.exists(path):
        try:
            return bool(open(path, encoding="utf-8").read().strip())
        except Exception:
            return False
    return False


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
            data = {"raw": out[:400]}
    if p.returncode != 0 and not data:
        data = {"error": (p.stderr or "").strip()[:300] or "exit %s" % p.returncode}
    return p.returncode, data


def read_status(repo, number):
    owner, _, name = repo.partition("/")
    code, data = grape(["issues", "detail", "--owner", owner, "--repo", name,
                        "--number", str(number)])
    d = (data or {}).get("issue") or data or {}
    return code, str(d.get("status") or "").lower().replace("-", "_")


def park(issue_id, repo, number, kind, reason, questions="", references="",
         review_points="", retries=1, dry_run=False):
    rec = {"schema": "human-gate/v1", "issue_id": issue_id, "repo": repo, "number": number,
           "kind": kind, "path": "", "before": "", "after": "", "retries": 0,
           "status": "failed", "findings": []}
    want = EXPECT.get(kind)
    if not want:
        rec["findings"].append({"code": "G0", "msg": "kind must be awaiting|pending"})
        return rec
    if not repo or not number:
        rec["findings"].append({"code": "G0", "msg": "--repo and --number are required "
                                                     "for the readback"})
        return rec

    code, before = read_status(repo, number)
    rec["before"] = before
    if dry_run:
        rec["path"] = "dry_run"
        rec["status"] = "dry_run"
        return rec

    def semantic():
        body = {}
        if kind == "awaiting":
            body = {"questions": questions or reason, "reason": reason}
        else:
            body = {"references": references or "", "review_points": review_points or reason}
        cmd = "awaiting-input" if kind == "awaiting" else "pending-review"
        return grape(["issues", cmd, "--issue_id", str(issue_id),
                      "--json", json.dumps(body, ensure_ascii=False)])

    def fallback():
        status = "awaiting_input" if kind == "awaiting" else "pending_review"
        return grape(["issues", "status", "--issue_id", str(issue_id),
                      "--json", json.dumps({"status": status}, ensure_ascii=False)])

    if session_token_present():
        rec["path"] = "semantic"
        code, data = semantic()
        if code in (401, 403):
            rec["findings"].append({"code": "G1", "msg": "session path rejected (%s), "
                                                         "falling back to issues status" % code})
            rec["path"] = "status"
            code, data = fallback()
    else:
        rec["path"] = "status"
        code, data = fallback()

    if code != 0:
        rec["findings"].append({"code": "G2", "msg": "park failed (exit %s)" % code, "resp": data})
        return rec

    for attempt in range(retries + 1):
        _, after = read_status(repo, number)
        rec["after"] = after
        if after in want:
            rec["status"] = "parked"
            rec["retries"] = attempt
            return rec
        rec["retries"] = attempt + 1
        if attempt < retries:
            # a comment event can flip pending_review back to active: re-park once
            if rec["path"] == "semantic":
                semantic()
            else:
                fallback()

    rec["findings"].append({"code": "G3",
                            "msg": "readback status %r not in %s after retry"
                                   % (rec["after"], sorted(want))})
    return rec


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--issue-id", required=True)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--number", required=True)
    ap.add_argument("--kind", required=True, choices=["awaiting", "pending"])
    ap.add_argument("--reason", required=True)
    ap.add_argument("--questions", default="")
    ap.add_argument("--references", default="")
    ap.add_argument("--review-points", default="")
    ap.add_argument("--retries", type=int, default=1)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json-out", action="store_true")
    a = ap.parse_args(argv)
    rec = park(a.issue_id, a.repo, a.number, a.kind, a.reason,
               questions=a.questions, references=a.references,
               review_points=a.review_points, retries=max(0, a.retries),
               dry_run=a.dry_run)
    print(json.dumps(rec, ensure_ascii=False, indent=2))
    return 0 if rec["status"] in ("parked", "dry_run") else 1


if __name__ == "__main__":
    sys.exit(main())
