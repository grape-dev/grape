"""深链特性（/app/<owner>/<repo>/#tasks/N）性能基准与万人级估算（2026-11-13）。

这条特性在运行期的额外开销只有两处，本脚本就测这两处：
  §1 SPA 首页响应：每个深链打开 = 一次 GET /app/<o>/<r>/，服务端读 index.html + 注入邮箱开关；
     这段是所有页面加载共用的既有路径，需要知道它的绝对成本与带宽。
  §2 GET /api/repos/member（缓存命中路径）：深链入口唯一新增的后端调用，用来把路径里的仓库
     解析成 currentRepo；仓库规模 10 → 5000 时它的成本（缓存命中不做回源）。
  §3 前端解析：js/deeplink.js 的字符串解析 + 在 N 个仓库里匹配目标（node 子进程实测）。
  §4 万人级折算：显式假设 + 峰值占用 + 带宽。

跑法：
    cd /root/grape-oss && PYTHONPATH=. .venv/bin/python scripts/perf_20261113_deeplink.py

隔离：临时 sqlite 库 + 假身份/假回源，不压生产、不打网络。
"""
from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
OUT_JSON = "/root/.hermes/cache/scratch/perf_deeplink.json"
DB = "/root/.hermes/cache/scratch/perf_deeplink.db"

os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
os.environ["GRAPE_MODE"] = "single"
os.environ["DEVOPS_DB_PATH"] = DB
for suf in ("", "-wal", "-shm"):
    if os.path.exists(DB + suf):
        os.remove(DB + suf)

RESULT = {"meta": {"db": DB, "backend": "sqlite", "date": "2026-11-13"}}


def pct(vals, p):
    s = sorted(vals)
    return s[max(0, min(len(s) - 1, int(round(p / 100.0 * (len(s) - 1)))))] if s else 0.0


def bench(fn, n=100, warmup=5):
    for _ in range(warmup):
        fn()
    vals = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        vals.append((time.perf_counter() - t0) * 1000.0)
    return {"n": n, "mean_ms": round(statistics.mean(vals), 2),
            "p50_ms": round(pct(vals, 50), 2), "p95_ms": round(pct(vals, 95), 2)}


def seed_repos(uid, n):
    from src.domains.mgmt.user import db as user_db
    user_db.clear_user_repos(uid)
    repos = [{"full_name": f"org{i % 20}/repo{i}", "owner": f"org{i % 20}", "name": f"repo{i}",
              "description": "seed", "role": "Admin", "is_admin": True,
              "repo_key": f"gitcode:org{i % 20}/repo{i}"} for i in range(n)]
    user_db.save_user_repos(uid, repos)
    return repos


def main():
    from fastapi.testclient import TestClient
    import src.api.grape_server as gs

    client = TestClient(gs.app, raise_server_exceptions=False)
    print("=" * 78)
    print("深链特性性能基准（sqlite 隔离库）")
    print("=" * 78)

    # ---------------- §1 SPA 首页
    html_probe = client.get("/app/acme/demo/")
    size = len(html_probe.content)
    spa = bench(lambda: client.get("/app/acme/demo/"), n=60)
    spa_en = bench(lambda: client.get("/en/app/acme/demo/"), n=30)
    health = bench(lambda: client.get("/api/health"), n=60)
    RESULT["spa"] = {"status": html_probe.status_code, "bytes": size,
                     "zh": spa, "en": spa_en, "health_ref": health}
    print(f"\n§1 SPA 首页响应：{size/1024:.1f} KB，HTTP {html_probe.status_code}")
    print(f"   /app/<o>/<r>/      mean {spa['mean_ms']}ms p95 {spa['p95_ms']}ms")
    print(f"   /en/app/<o>/<r>/   mean {spa_en['mean_ms']}ms p95 {spa_en['p95_ms']}ms")
    print(f"   对照 /api/health   mean {health['mean_ms']}ms p95 {health['p95_ms']}ms")

    # §1b 拆一下 4.x ms 花在哪：读文件 + 邮箱注入（不含 ASGI 框架开销）
    static_dir = os.path.join(ROOT, "src", "api", "static")
    def _raw_read():
        with open(os.path.join(static_dir, "index.html"), encoding="utf-8") as f:
            return f.read()

    raw = bench(_raw_read, n=100)
    RESULT["spa"]["file_read_only"] = raw
    print(f"   index.html 纯读取 mean {raw['mean_ms']}ms（占比 "
          f"{raw['mean_ms'] / max(spa['mean_ms'], 0.001) * 100:.1f}%）；其余为 ASGI/测试客户端开销"
          f"（对照 /api/health 同量级 → 该成本属既有页面加载，不是深链新增）")

    # ---------------- §2 /repos/member（缓存命中）
    from src.domains.mgmt.routes import repos as repos_route
    from src.domains.mgmt.auth import grape_account_db as acct_db

    USER = {"id": 424242, "username": "deeplink_user", "auth_type": "jwt", "org_id": 0}
    fresh_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # 只打桩「回源/身份/陈旧探针」，DB 读取保持真实（缓存命中路径）
    repos_route.user_db.get_user_repos_synced_at = lambda uid: fresh_ts
    acct_db.get_user_identities = lambda uid: [{"provider": "gitcode"}]
    repos_route.with_oauth_token = lambda *a, **kw: []          # 命中缓存不应回源
    repos_route._start_stale_probe_async = lambda *a, **kw: None

    curve = {}
    for n in (10, 200, 1000, 5000):
        cached = seed_repos(USER["id"], n)
        # 深链要匹配的目标：取列表中部的一条，含大小写不一致（前端 sameRepo 不区分大小写）
        target = cached[n // 2]["full_name"]
        t0 = time.perf_counter()
        res = repos_route.list_member_repos(USER, provider="", refresh=0)
        first_ms = (time.perf_counter() - t0) * 1000.0
        got = [r for r in res["repos"]]
        hit = [r for r in got if r["full_name"].lower() == target.lower()]
        curve[n] = {
            "bench": bench(lambda: repos_route.list_member_repos(USER, provider="", refresh=0),
                           n=20 if n >= 1000 else 50, warmup=2),
            "first_call_ms": round(first_ms, 2),
            "returned": len(got),
            "cached_flag": bool(res.get("_cached")),
            "target_found": bool(hit),
            "payload_bytes": len(json.dumps(res, ensure_ascii=False)),
        }
        print(f"\n§2 /repos/member 仓库数 {n}：返回 {len(got)} 条，目标命中 {bool(hit)}，"
              f"payload {curve[n]['payload_bytes']/1024:.1f} KB")
        print(f"   mean {curve[n]['bench']['mean_ms']}ms p95 {curve[n]['bench']['p95_ms']}ms"
              f"（首跑 {first_ms:.1f}ms，_cached={res.get('_cached')}）")
    RESULT["repos_member"] = curve

    # ---------------- §3 前端解析（node 微基准）
    node_script = r"""
const path=require('path');
// node -e <script> ROOT N -> 对应 argv[1] / argv[2]（-e 模式没有脚本路径占位）
const DL=require(path.join(process.argv[1],'src/api/static/js/deeplink.js'));
const N=Number(process.argv[2]);
const repos=[]; for (let i=0;i<N;i++) repos.push({full_name:'org'+(i%20)+'/repo'+i, owner:'org'+(i%20), name:'repo'+i});
const target=repos[Math.floor(N/2)].full_name.toUpperCase();
function once(){
  const ctx=DL.parseAppPath('/app/'+target.toLowerCase()+'/');
  for (let i=0;i<repos.length;i++){
    const full=repos[i].full_name;
    if (DL.sameRepo(full, ctx.full)) return ctx;
  }
  return null;
}
const ITER=20000;
for (let i=0;i<500;i++) once();
const t0=process.hrtime.bigint();
let hit=null;
for (let i=0;i<ITER;i++) hit=once();
const t1=process.hrtime.bigint();
console.log(JSON.stringify({n:N, iter:ITER,
  us_per_iter: Number(t1-t0)/1000/ITER, hit: !!hit}));
"""
    js = {}
    for n in (200, 1000, 5000):
        out = subprocess.run(["node", "-e", node_script, ROOT, str(n)],
                             capture_output=True, text=True, timeout=120)
        if out.returncode != 0:
            js[n] = {"error": (out.stderr or "")[:200]}
        else:
            js[n] = json.loads(out.stdout.strip().splitlines()[-1])
    RESULT["frontend_parse"] = js
    print("\n§3 前端解析（node 实测，解析路径 + 在 N 仓库里匹配）")
    for n, v in js.items():
        if "error" in v:
            print(f"   N={n}: ERROR {v['error']}")
        else:
            print(f"   N={n}: {v['us_per_iter']:.1f} µs/次（含匹配），命中 {v['hit']}")

    # ---------------- §4 万人级折算
    daily = {
        "users": 10_000,
        "deep_link_opens_per_user_day": 5,       # 收到的通知/IM 卡片点击、书签、转发链接
        "requests_per_open": {"spa": 1, "repos_member": 1},
    }
    opens = daily["users"] * daily["deep_link_opens_per_user_day"]
    daily["opens_per_day"] = opens
    daily["avg_qps"] = round(opens / 86400.0, 3)
    daily["peak_qps_10x"] = round(daily["avg_qps"] * 10, 2)
    spa_p95 = spa["p95_ms"]
    member_p95 = curve[1000]["bench"]["p95_ms"]
    daily["capacity"] = {
        "spa_single_worker_rps": round(1000.0 / max(spa_p95, 0.001), 1),
        "member_single_worker_rps": round(1000.0 / max(member_p95, 0.001), 1),
    }
    daily["peak_load"] = {
        "spa_pct_of_one_worker": round(daily["peak_qps_10x"] / daily["capacity"]["spa_single_worker_rps"] * 100, 2),
        "member_pct_of_one_worker": round(daily["peak_qps_10x"] / daily["capacity"]["member_single_worker_rps"] * 100, 2),
        "bandwidth_MB_per_peak_hour": round(daily["peak_qps_10x"] * 3600 * size / 1024 / 1024, 1),
    }
    RESULT["ten_thousand_users"] = daily
    print(f"\n§4 万人级折算：{daily['users']} 用户 × {daily['deep_link_opens_per_user_day']} 次打开/天 "
          f"= {opens:,} 次/天（均值 {daily['avg_qps']} 次/秒，峰值 ×10 = {daily['peak_qps_10x']}/秒）")
    print(f"   每次打开：1 次 SPA 首页（{size/1024:.1f} KB）+ 1 次 /repos/member")
    print(f"   单 worker 容量：SPA ≈{daily['capacity']['spa_single_worker_rps']} rps，"
          f"/repos/member ≈{daily['capacity']['member_single_worker_rps']} rps")
    print(f"   峰值占用：SPA {daily['peak_load']['spa_pct_of_one_worker']}% / "
          f"member {daily['peak_load']['member_pct_of_one_worker']}%（单进程口径）")
    print(f"   首页带宽：峰值小时 ≈{daily['peak_load']['bandwidth_MB_per_peak_hour']} MB")

    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(RESULT, f, ensure_ascii=False, indent=2)
    print(f"\n结果已落盘：{OUT_JSON}")


if __name__ == "__main__":
    main()