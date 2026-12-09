"""MR !3108 Issue #5204: push→tip 可见性滞后——平台事件流推导口径（口径 A）。

方法：拉取平台（grape API）本仓事件流，把 ``pull_request_updated`` 事件
（payload.object_attributes.last_commit.id = push 侧新 head；事件 created_at =
push 到达平台时间）与其后同 PR 最早一次 a2a 派发的 ``delivery_sha`` +
``delivery_sha_resolved_at``（payload，来源 pulls.get:head.sha 的 provider 真实
往返）配对：

- ``delivery_sha == push 新 head`` → provider 已在该时点可见 → 该时点差为
  可见性滞后的**上界**样本（含派发管线时延）；
- ``delivery_sha != push 新 head`` → provider 仍返回旧 head → 该时点差为滞后
  的**下界**样本（head 冻结现象，Issue #5204）。

局限（如实）：派发侧时延叠加在上界样本里；且本仓 a2a 派发与 push 事件在
时间上大量不相交，可配对样本远少于 push 事件总数——见输出 ``paired`` 计数。

凭据：平台 API token 从环境变量 ``GRAPE_API_TOKEN`` 读取；API base、repo、
输出路径均可 CLI 覆盖（无 /root 硬编码，无明文 token）。
"""
from __future__ import annotations

import argparse
import collections
import datetime
import json
import os
import urllib.request

DEFAULT_API = "https://www.grapedev.cn"
DEFAULT_REPO_OWNER = "grape-dev"
DEFAULT_REPO_NAME = "grape"


def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _get(api: str, path: str, token: str):
    req = urllib.request.Request(api + path, headers={
        "Authorization": "Bearer " + token})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _t(s: str):
    s = str(s or "").replace("Z", "+00:00")
    d = datetime.datetime.fromisoformat(s)
    if d.tzinfo is None:
        d = d.replace(tzinfo=datetime.timezone.utc)
    return d


def collect(api: str, owner: str, repo: str, token: str,
            since_cutoff: str) -> tuple[list, list]:
    """扫描事件列表页，返回 (push_events, a2a_sha_records)。"""
    pushes: list = []
    a2a: list = []
    page = 1
    while page <= 200:
        d = _get(api, f"/api/events/{owner}/{repo}?page={page}&page_size=100",
                 token)
        evs = d.get("events") or []
        if not evs:
            break
        stop = False
        for e in evs:
            t = str(e.get("event_type") or "")
            if t == "pull_request_updated":
                pushes.append({"seq": e["seq"], "created_at": e["created_at"]})
            elif t == "a2a_event" and e.get("agent_type") in ("qa", "coding"):
                a2a.append({"seq": e["seq"], "created_at": e["created_at"]})
            if e.get("created_at", "9") < since_cutoff:
                stop = True
        if stop:
            break
        page += 1
    # payload 细节
    push_rows = []
    for p in pushes:
        try:
            det = _get(api, f"/api/events/detail/{p['seq']}", token)
        except Exception:
            continue
        oa = (det.get("payload") or {}).get("object_attributes") or {}
        iid = str(oa.get("iid") or "")
        sha = ((oa.get("last_commit") or {}).get("id") or "").strip()
        if iid and sha:
            push_rows.append({"seq": p["seq"], "created_at": p["created_at"],
                              "pr": iid, "pushed_sha": sha})
    a2a_rows = []
    for a in a2a:
        try:
            det = _get(api, f"/api/events/detail/{a['seq']}", token)
        except Exception:
            continue
        p = det.get("payload") or {}
        pr = str(p.get("pr_number") or "")
        ds = str(p.get("delivery_sha") or "").strip()
        ra = str(p.get("delivery_sha_resolved_at") or "").strip()
        if pr and ds and ra:
            a2a_rows.append({"seq": a["seq"], "pr": pr, "delivery_sha": ds,
                             "resolved_at": ra})
    return push_rows, a2a_rows


def pair(push_rows: list, a2a_rows: list):
    pushes = collections.defaultdict(list)
    for p in push_rows:
        pushes[p["pr"]].append((_t(p["created_at"]), p["pushed_sha"]))
    for k in pushes:
        pushes[k].sort()
    fresh, stale = [], []
    for a in a2a_rows:
        t = _t(a["resolved_at"])
        prior = [p for p in pushes.get(a["pr"], []) if p[0] <= t]
        if not prior:
            continue
        pt, psha = prior[-1]
        dt = (t - pt).total_seconds()
        rec = {"pr": a["pr"], "dt_s": round(dt, 1),
               "fresh": a["delivery_sha"] == psha,
               "resolved_at": a["resolved_at"],
               "resolved_sha": a["delivery_sha"][:12],
               "pushed_sha": psha[:12]}
        (fresh if rec["fresh"] else stale).append(rec)
    return fresh, stale


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--api", default=DEFAULT_API)
    ap.add_argument("--owner", default=DEFAULT_REPO_OWNER)
    ap.add_argument("--repo", default=DEFAULT_REPO_NAME)
    ap.add_argument("--since", default="2026-12-04",
                    help="事件扫描下限（UTC 日期），只扫此后的页")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(
        os.path.abspath(__file__)), "push_tip_ttl_eventstream_raw.json"))
    args = ap.parse_args()
    token = os.environ.get("GRAPE_API_TOKEN", "")
    if not token:
        raise SystemExit("GRAPE_API_TOKEN env var required (no plaintext args)")

    push_rows, a2a_rows = collect(args.api, args.owner, args.repo, token,
                                 args.since + "T00:00")
    fresh, stale = pair(push_rows, a2a_rows)
    data = {
        "meta": {
            "api": args.api, "repo": f"{args.owner}/{args.repo}",
            "since": args.since, "collected_at": _now_iso(),
            "method": "pull_request_updated(last_commit.id, created_at) joined "
                      "with next a2a delivery_sha/delivery_sha_resolved_at "
                      "(pulls.get:head.sha); fresh=upper bound, stale=lower "
                      "bound of provider visibility lag (includes dispatch "
                      "pipeline latency)",
        },
        "push_events": len(push_rows),
        "a2a_sha_records": len(a2a_rows),
        "paired": len(fresh) + len(stale),
        "fresh_upper_bounds": sorted(fresh, key=lambda r: r["dt_s"]),
        "stale_lower_bounds": sorted(stale, key=lambda r: r["dt_s"]),
    }
    with open(args.out, "w") as f:
        json.dump(data, f, indent=2)
    print(json.dumps({k: v for k, v in data.items()
                      if k not in ("fresh_upper_bounds", "stale_lower_bounds")},
                     indent=2))


if __name__ == "__main__":
    main()
