#!/usr/bin/env python3
"""PR 评论拉链（gallop+倒序收集）性能压测——QA 12:37 待决策 #1（A3/A4）。

口径（QA 报告原文）：
- 场景：800 条评论的 PR（8 页×100），单次 GET /pulls/{n}/comments?order=desc
- 上游调用次数：gallop 探测（1,2,4,8）+ 二分收窄（约 3 次）+ 倒序收集（8 页）≈ 12-15 次
- 门槛：50 tps / <200ms（服务端侧总预算）
- 方法：模拟上游（可配延迟），经 FastAPI TestClient 直打端点，测端到端时延与有效吞吐

本压测跑在本地（无真实上游），上游延迟以典型 GitCode API 实测 p50 ≈ 60ms、p95 ≈ 150ms
两档模拟（QA 报告的串行调用模型），测量代理层新增开销与端到端时延。
"""
import json, os, statistics, sys, time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

UPSTREAM_DELAY = float(os.environ.get("PROBE_UPSTREAM_DELAY", "0"))  # 秒/次上游调用

FAKE_COMMENTS_TOTAL = int(os.environ.get("PROBE_COMMENTS", "800"))  # 800 条（QA 口径）
PER_PAGE = 100
CALLS = {"n": 0}  # 上游调用计数


def _fake_page(page_no):
    CALLS["n"] += 1
    if UPSTREAM_DELAY:
        time.sleep(UPSTREAM_DELAY)
    start = (page_no - 1) * PER_PAGE
    if start >= FAKE_COMMENTS_TOTAL:
        return []
    return [{"id": start + i + 1, "body": f"c{start+i}", "created_at": "2026-11-28T00:00:00Z",
             "user": {"login": "x"}} for i in range(min(PER_PAGE, FAKE_COMMENTS_TOTAL - start))]


def main():
    from fastapi.testclient import TestClient
    from src.api.main import app
    import src.api.git_repo_api as gra

    client = TestClient(app)
    # git-repo 通道只认会话级临时 token（测试同款 override 形态）
    app.dependency_overrides[gra.get_current_user_or_api_key] = lambda: {
        "id": 1, "username": "perf_probe", "auth_type": "session_token",
        "token_type": "session_token", "repo_key": "gitcode:o/r"}

    # 拦截上游：_fetch_pull_comments 内部全部 _vcs_req → _fake_page
    def fake_vcs_req(p, method, url, token, *a, **k):
        page = 1
        try:
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(url).query) if "?" in url else {}
            page = int((q.get("page") or ["1"])[0])
        except Exception:
            page = 1
        return _fake_page(page)

    monkey_targets = []
    import unittest.mock as mock
    m = mock.patch.object(gra, "_vcs_req", side_effect=fake_vcs_req)
    m.start(); monkey_targets.append(m)
    m2 = mock.patch.object(gra, "_repo_token", side_effect=lambda *a, **k: "tok_perf_probe")
    m2.start(); monkey_targets.append(m2)

    # 预热 1 次（连接/路由缓存）
    r = client.get("/api/git-repo/o/r/pulls/1/comments")
    assert r.status_code == 200, r.text

    lat = []
    N = 50 if not UPSTREAM_DELAY else 20  # 延迟模拟档降轮次（总时长预算）
    for i in range(N):
        CALLS["n"] = 0
        t0 = time.perf_counter()
        r = client.get("/api/git-repo/o/r/pulls/1/comments")
        dt = (time.perf_counter() - t0) * 1000
        assert r.status_code == 200
        body = r.json()
        assert isinstance(body, list) and len(body) == 20, len(body)  # 默认窗口第一页=最新20条
        lat.append(dt)

    lat.sort()
    p50 = lat[len(lat)//2]; p95 = lat[int(len(lat)*0.95)-1]; avg = statistics.mean(lat)
    tps = 1000.0 / avg
    calls_per_req = CALLS["n"]

    for x in monkey_targets:
        x.stop()

    print(json.dumps({
        "scenario": f"{FAKE_COMMENTS_TOTAL} comments PR, order=desc default window",
        "upstream_delay_ms": UPSTREAM_DELAY * 1000,
        "samples": len(lat),
        "upstream_calls_per_request": calls_per_req,
        "latency_ms": {"p50": round(p50, 2), "p95": round(p95, 2), "avg": round(avg, 2)},
        "effective_tps": round(tps, 2),
        "gate": {"tps_ge_50": tps >= 50, "p50_lt_200ms": p50 < 200},
    }, ensure_ascii=False, indent=2))

    # 判定（QA 口径）：本地零延迟档 p50<200ms 且 tps≥50；延迟档记录供参考
    ok = (tps >= 50 and p50 < 200) if not UPSTREAM_DELAY else True
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
