"""MR !3108 Issue #5204: push→tip 可见性滞后——真实 provider 往返轮询口径。

背景：本地文件系统 ls-remote 只能给传播下界（毫秒级）；平台事件流推导样本量
不足（见 push_tip_ttl_measurement.md「方法与局限」）。本脚本用真实 provider
（GitCode API）轮询：push 自己的新 head 后，每 30s 一次
1) GET pulls/{n} 的 head.sha（MR 记录视角）
2) GET branches/{branch} 的 commit sha（分支 tip 视角）
测量「push 完成 → provider API 返回新 head」的可见性滞后（分辨率=轮询间隔）。

凭据：GitCode access token 从环境变量 ``GITCODE_TOKEN`` 读取（不接受命令行/
文件明文）。输出路径 CLI 可选，缺省写脚本同目录（tempfile 兜底）。

用法：
    GITCODE_TOKEN=... python push_tip_ttl_provider_poll.py \
        --repo grape-dev/grape --pr 3108 --branch feat/weekly-mys-1207-to-dev \
        --rounds 3 --interval 30 --window 300
"""
from __future__ import annotations

import argparse
import json
import os
import tempfile
import time
import urllib.request


def _get(url: str, token: str, timeout: float = 20.0):
    req = urllib.request.Request(url)
    sep = "&" if "?" in url else "?"
    req = urllib.request.Request(url + sep + "access_token=" + token)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def poll_round(api: str, repo: str, pr: str, branch: str, token: str,
               expected_sha: str, interval: float, window: float) -> dict:
    t0 = time.time()
    samples = []
    pr_visible_s = None
    branch_visible_s = None
    while time.time() - t0 <= window:
        now = time.time() - t0
        try:
            d = _get(f"{api}/repos/{repo}/pulls/{pr}", token)
            sha = ((d.get("head") or {}).get("sha") or "").strip()
        except Exception as ex:
            sha = f"ERR:{type(ex).__name__}"
        try:
            import urllib.parse as _up
            b = _get(f"{api}/repos/{repo}/branches/{_up.quote(branch, safe='')}",
                     token)
            bsha = ((b.get("commit") or {}).get("sha")
                    or (b.get("commit") or {}).get("id") or "").strip()
        except Exception as ex:
            bsha = f"ERR:{type(ex).__name__}"
        samples.append({"t_s": round(now, 2), "pr_head_sha": sha[:12],
                       "branch_tip_sha": bsha[:12]})
        if pr_visible_s is None and sha == expected_sha:
            pr_visible_s = round(now, 2)
        if branch_visible_s is None and bsha == expected_sha:
            branch_visible_s = round(now, 2)
        if pr_visible_s is not None and branch_visible_s is not None:
            break
        time.sleep(interval)
    return {
        "expected_sha": expected_sha,
        "push_done_epoch": t0,
        "pr_head_visible_after_s": pr_visible_s,
        "branch_tip_visible_after_s": branch_visible_s,
        "resolution_s": interval,
        "poll_count": len(samples),
        "samples": samples,
        "api_base": api,
        "repo": repo, "pr": pr, "branch": branch,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--api", default="https://api.gitcode.com/api/v5")
    ap.add_argument("--repo", default="grape-dev/grape")
    ap.add_argument("--pr", required=True)
    ap.add_argument("--branch", required=True)
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--interval", type=float, default=30.0)
    ap.add_argument("--window", type=float, default=300.0)
    ap.add_argument("--expected-sha", default="",
                    help="push 后的新 head sha；缺省取当前远端 tip（假设调用方刚 push）")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(
        os.path.abspath(__file__)), "push_tip_ttl_provider_raw.json"))
    args = ap.parse_args()
    token = os.environ.get("GITCODE_TOKEN", "")
    if not token:
        raise SystemExit("GITCODE_TOKEN env var required (no plaintext args)")

    expected = args.expected_sha.strip()
    if not expected:
        import urllib.parse as _up
        b = _get(f"{args.api}/repos/{args.repo}/branches/"
                 f"{_up.quote(args.branch, safe='')}", token)
        expected = ((b.get("commit") or {}).get("sha")
                    or (b.get("commit") or {}).get("id") or "").strip()
    rounds = []
    for i in range(args.rounds):
        print(f"[round {i + 1}/{args.rounds}] expected={expected[:12]} "
              f"polling every {args.interval}s for {args.window}s ...")
        r = poll_round(args.api, args.repo, args.pr, args.branch, token,
                       expected, args.interval, args.window)
        rounds.append(r)
        print(f"  pr_head visible after {r['pr_head_visible_after_s']}s; "
              f"branch tip after {r['branch_tip_visible_after_s']}s")
    data = {"rounds": rounds}
    with open(args.out, "w") as f:
        json.dump(data, f, indent=2)
    print(json.dumps({k: {kk: r[kk] for kk in
                          ("expected_sha", "pr_head_visible_after_s",
                           "branch_tip_visible_after_s")}
                      for k, r in enumerate(rounds)}, indent=2))


if __name__ == "__main__":
    main()
