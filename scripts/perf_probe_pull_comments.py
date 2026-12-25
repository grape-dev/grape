#!/usr/bin/env python3
import json, os, statistics, sys, time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

UPSTREAM_DELAY = float(os.environ.get("PROBE_UPSTREAM_DELAY", "0"))

FAKE_COMMENTS_TOTAL = int(os.environ.get("PROBE_COMMENTS", "800"))
PER_PAGE = 100
CALLS = {"n": 0}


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
    app.dependency_overrides[gra.get_current_user_or_api_key] = lambda: {
        "id": 1, "username": "perf_probe", "auth_type": "session_token",
        "token_type": "session_token", "repo_key": "gitcode:o/r"}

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

    r = client.get("/api/git-repo/o/r/pulls/1/comments")
    assert r.status_code == 200, r.text

    lat = []
    N = 50 if not UPSTREAM_DELAY else 20
    for i in range(N):
        CALLS["n"] = 0
        t0 = time.perf_counter()
        r = client.get("/api/git-repo/o/r/pulls/1/comments")
        dt = (time.perf_counter() - t0) * 1000
        assert r.status_code == 200
        body = r.json()
        assert isinstance(body, list) and len(body) == 20, len(body)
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

    ok = (tps >= 50 and p50 < 200) if not UPSTREAM_DELAY else True
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
