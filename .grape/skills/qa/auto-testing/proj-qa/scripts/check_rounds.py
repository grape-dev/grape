#!/usr/bin/env python3
"""Count QA REJECT rounds for an issue; stop rework when the limit is reached.

Usage: check_rounds.py --owner o --repo r --number 51 [--limit 2]
Exit 0 = may rework; 3 = limit reached (must stop, go pending_review); 1 = query error.
"""
import argparse
import json
import subprocess
import sys


def grape(args, timeout=90):
    r = subprocess.run(["grape", "--timeout", str(timeout)] + args,
                       capture_output=True, text=True)
    return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()


def qa_rounds(pipe):
    segs = pipe.get("segments") or []
    rounds = []
    for s in segs:
        if s.get("agent") != "qa" or s.get("status") != "completed":
            continue
        summary = ((s.get("output") or {}).get("result_ref") or {}).get("summary") or ""
        verdict = "REJECT" if "REJECT" in summary else ("PASS" if "PASS" in summary else "?")
        rounds.append({"seq": s.get("seq"), "verdict": verdict})
    return rounds


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--owner", required=True)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--number", required=True)
    ap.add_argument("--limit", type=int, default=2)
    a = ap.parse_args()
    rc, out, err = grape(["issues", "pipeline", "--owner", a.owner, "--repo", a.repo,
                          "--number", str(a.number), "--json-out"])
    if rc != 0:
        print("ERROR: %s" % (err or out))
        return 1
    try:
        pipe = json.loads(out)
    except Exception:
        print("ERROR: pipeline not json")
        return 1
    rounds = qa_rounds(pipe)
    rejects = [r for r in rounds if r["verdict"] == "REJECT"]
    print("qa_rounds=%d rejects=%d last=%s" % (len(rounds), len(rejects),
                                               rounds[-1]["verdict"] if rounds else "-"))
    if len(rejects) >= a.limit:
        print("STOP: REJECT 已达 %d 轮（上限 %d），必须转 pending_review 交人工，不得再自动返工"
              % (len(rejects), a.limit))
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())