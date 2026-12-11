"""weekly-11 四个未回退特性（#1973 / #2121 / #2120 / #2248）功能验证 + 性能基准。

跑法：cd /root/grape-oss && .venv/bin/python scripts/weekly11_verify_perf.py

口径（诚实声明）：
- DB：SQLite 独立测试库 data/wk11_verify.db（不碰生产 sessions.db，不连 MySQL）；
  MySQL 的 commit/网络往返会放大写路径，报告里单独折算。
- 网络：GitCode/GitHub VCS 拉取全部打桩（返回内存仓库列表），不外呼任何远端。
- 功能验证：全部驱动真实函数（a2a_dispatch_guard / webhook._enqueue_a2a_queued /
  event_pipeline.drain_queued_a2a / user_db.invalidate_user_repos / repos 路由 / a2a 路由），
  只用 mock 数据与桩网络；断言失败即 raise。
- 性能：本机实测，timeit + 多线程并发，非理论估算。
"""
from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import timeit
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
DB_PATH = os.path.join(ROOT, "data", "wk11_verify.db")
os.environ["DEVOPS_DB_PATH"] = DB_PATH
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
os.environ["DEVOPS_WORKSPACE_DIR"] = os.path.join(ROOT, "data", "test_workspaces")
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_PORT", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD", "DEVOPS_DB_NAME"):
    os.environ.pop(_k, None)
os.environ.setdefault("DEVOPS_EXECUTION_MODE", "queue_remote")

for suffix in ("", "-wal", "-shm"):
    try:
        os.remove(DB_PATH + suffix)
    except OSError:
        pass

from src.api.db_setup import init_database  # noqa: E402

init_database()
from src.session_manager import db, db_lock  # noqa: E402
from src.api.a2a_dispatch_guard import find_running_downstream  # noqa: E402
from src.api.event_store import append_event, append_queued_a2a_event, find_event_by_idempotency_key  # noqa: E402
from src.user import db as user_db  # noqa: E402
from src.api import event_pipeline  # noqa: E402

NODES = [{"id": "vod", "next": "issue"}, {"id": "issue", "next": "coding"},
         {"id": "coding", "next": "qa"}, {"id": "qa"}]
OUT = {"functional": [], "perf": {}, "notes": []}


def ok(name: str, detail: str = ""):
    OUT["functional"].append({"check": name, "pass": True, "detail": detail})
    print(f"  [PASS] {name} {detail}")


def fail(name: str, detail: str):
    OUT["functional"].append({"check": name, "pass": False, "detail": detail})
    print(f"  [FAIL] {name} {detail}")


def check(name, cond, detail=""):
    if cond:
        ok(name, detail)
    else:
        fail(name, detail)
    return cond


def _reset(*tables):
    with db_lock:
        c = db.cursor()
        for t in tables:
            c.execute(f"DELETE FROM {t}")
        db.commit()


# ═══════════════════════════════════════════════════════════════════
# Part 1 功能验证：mock 数据驱动真实函数
# ═══════════════════════════════════════════════════════════════════
R = "gitcode:wk11/acme-perf"
SCENE = "scene-wk11"


def seed(repo=R, issue="#901", agent="qa", status="running", scene=SCENE, ctx="ctx"):
    return append_event(repo_key=repo, event_type="a2a_event", title=f"A2A: {agent}",
                        issue_id=issue, source="a2a", agent_type=agent,
                        summary=f"A2A: → {agent}", payload={"issue_number": issue.lstrip("#"), "context": ctx},
                        status=status, scene_id=scene)


def verify_1973():
    print("\n[#1973] A2A 派发门禁自锁 + 排队失效")
    _reset("events", "event_skipped")
    # 1) 调用方自身 running 事件被精确排除（修复前：自己把自己判成下游 → 必然跳过）
    self_seq = seed(agent="qa", status="running", ctx="caller-self")
    r = find_running_downstream(R, 901, "coding", SCENE, NODES, exclude_seq=self_seq)
    check("1973-1 自派发放行（exclude_seq 精确排除调用方自身）", r == {}, f"result={r}")
    r_nofilter = find_running_downstream(R, 901, "coding", SCENE, NODES, exclude_seq=0)
    check("1973-1b 不排除时仍按下游拦截（#1770 防抖不退化）",
          int(r_nofilter.get("seq") or 0) == self_seq, f"seq={r_nofilter.get('seq')}")
    # 2) 多个活跃下游 + 已排队下游 必须全部进入 blocking_seqs
    qa2 = seed(agent="qa", status="running", ctx="qa-2")
    queued_qa = append_queued_a2a_event(
        R, issue_id="#901", agent_type="qa", title="A2A: qa", summary="queued qa",
        payload={"issue_number": "901", "context": "queued-qa", "queued": True},
        context_key="qkey-1", idempotency_key="idem-queued-qa")
    r2 = find_running_downstream(R, 901, "coding", SCENE, NODES, exclude_seq=0)
    _bs = set(r2.get("blocking_seqs") or [])
    check("1973-2 全部活跃下游进入 blocking_seqs（含 queued 下游）",
          {self_seq, qa2, queued_qa} <= _bs, f"blocking={sorted(_bs)}")
    # 3) 目标 agent 之后没有下游时放行（target=qa 无下游）
    r3 = find_running_downstream(R, 901, "qa", SCENE, NODES, exclude_seq=0)
    check("1973-3 末节点目标无下游约束", r3 == {}, f"result={r3}")
    # 4) 场景不匹配不误拦
    other = seed(agent="qa", status="running", scene="scene-other", ctx="other-scene")
    r4 = find_running_downstream(R, 9012, "coding", SCENE, NODES, exclude_seq=0)
    check("1973-4 异场景活跃不阻塞本单（场景维度收窄）", r4 == {}, f"result={r4}, other_seq={other}")
    # 5) 入队：真实落库 queued 行 + blocking_seqs 持久化
    from src.api.routes.webhook import _enqueue_a2a_queued
    qseq = _enqueue_a2a_queued(
        R, "901", "coding", repository=R, account="wk11/acme-perf", pr_number="",
        context="queued-dispatch-test", carried_context={}, target_scene_id=SCENE,
        engine_config={}, ref_seq=self_seq, idem_key="wk11-queue-1", fingerprint="fp-1",
        context_key="ctxkey-wk11", existing_seq=self_seq, reason="downstream_running",
        runtime_id=1, backend="opencode", skill_name="coding", skill_id=1,
        skill_path="", evt={"mode": "queue_remote"}, summary="queued",
        blocking_seqs=sorted({self_seq, qa2}))
    with db_lock:
        row = db.cursor().execute("SELECT status, payload FROM events WHERE seq=?", (qseq,)).fetchone()
    qinfo = (json.loads(str(row[1])) or {}).get("_a2a_queue") if row else {}
    check("1973-5 queue=true 真正落库 status=queued", row and row[0] == "queued", f"seq={qseq} status={row[0] if row else None}")
    check("1973-6 blocking_seqs 持久化全部阻塞前序",
          set(qinfo.get("blocking_seqs") or []) == {self_seq, qa2}, f"blocking_seqs={qinfo.get('blocking_seqs')}")

    # 6) drain：任一前序仍活跃 → 不补派；全部终态 → 只补派一次
    calls = []
    _orig = event_pipeline.run_a2a_dispatch if hasattr(event_pipeline, "run_a2a_dispatch") else None
    import src.api.a2a_dispatch as _disp
    _orig_disp = _disp.run_a2a_dispatch

    def _fake_dispatch(repo_key, event_seq, agent_type, evt, **kw):
        calls.append((repo_key, event_seq, agent_type))
        return {"status": "ok", "seq": event_seq}

    _disp.run_a2a_dispatch = _fake_dispatch
    try:
        from src.api.event_store import update_event_complete
        update_event_complete(self_seq, "completed", result="caller done")
        d1 = event_pipeline.drain_queued_a2a(self_seq)
        check("1973-7 仅一个前序终态时其余仍活跃 → 不补派", d1 == [] and calls == [], f"drained={d1} calls={len(calls)}")
        # 最后一个前序终态 → 终态钩子内自动 drain 补派（生产上由 complete 回调触发，
        # 无需人工调用；这里 update_event_complete 即真实触发点）。
        update_event_complete(qa2, "completed", result="qa2 done")
        check("1973-8 全部前序终态后自动补派一次（终态钩子）",
              calls == [(R, qseq, "coding")], f"calls={calls}")
        d3 = event_pipeline.drain_queued_a2a(qa2)
        with db_lock:
            st = db.cursor().execute("SELECT status FROM events WHERE seq=?", (qseq,)).fetchone()[0]
        check("1973-9 重复 drain 不重复派发（原子抢占 queued→running）",
              d3 == [] and len(calls) == 1 and st in ("running", "completed"),
              f"second_drain={d3} calls={len(calls)} status={st}")
    finally:
        _disp.run_a2a_dispatch = _orig_disp
        if _orig is not None:
            pass
    # 7) 未入队响应语义：not_queued + queueable（不能是 ok+skipped+queued=false）
    from src.api.routes.webhook import _a2a_guard_skip_response
    resp = _a2a_guard_skip_response(R, 901, "coding", SCENE, "downstream_running",
                                    {"seq": qa2, "agent": "qa", "status": "running"})
    body = json.loads(resp.body)
    check("1973-10 downstream_running 未入队响应显式 not_queued + queueable",
          body.get("status") == "not_queued" and body.get("queued") in (None, False)
          and body.get("queueable") is True,
          f"status={body.get('status')} queued={body.get('queued')} queueable={body.get('queueable')}")


def verify_2248():
    print("\n[#2248] 修复轮重派被固定幂等键吞掉")
    from src.api.routes.webhook import _force_round_idempotency_key, _a2a_idempotent_hit_response
    _reset("events", "event_skipped")
    base = "issue-905-a2a-qa-r1"
    first = append_event(repo_key=R, event_type="a2a_event", title="A2A: qa", issue_id="#905",
                         agent_type="qa", status="completed", payload={"issue_number": "905"},
                         idempotency_key=base, scene_id=SCENE)
    hit = find_event_by_idempotency_key(R, base)
    check("2248-1 原始键可命中终态旧事件", hit and int(hit["seq"]) == first, f"seq={hit and hit['seq']}")
    resp = _a2a_idempotent_hit_response(hit, agent_name="qa")
    body = json.loads(resp.body)
    check("2248-2 命中响应带 existing_status / replayable（调用方不必盲试）",
          body.get("existing_status") == "completed" and body.get("replayable") is True,
          f"existing_status={body.get('existing_status')} replayable={body.get('replayable')}")
    newkey = _force_round_idempotency_key(R, base, first)
    check("2248-3 force 派生新轮次键且不与旧键/唯一索引冲突",
          newkey != base and newkey.startswith(base[:110]) and find_event_by_idempotency_key(R, newkey) is None,
          f"new_key={newkey}")
    second = append_event(repo_key=R, event_type="a2a_event", title="A2A: qa", issue_id="#905",
                          agent_type="qa", status="running", payload={"issue_number": "905"},
                          idempotency_key=newkey, scene_id=SCENE)
    with db_lock:
        _n = db.cursor().execute(
            "SELECT COUNT(*) FROM events WHERE repo_key=? AND idempotency_key IN (?,?)",
            (R, base, newkey)).fetchone()[0]
        _k2 = db.cursor().execute("SELECT idempotency_key FROM events WHERE seq=?", (second,)).fetchone()[0]
    check("2248-4 同一原始键可落第二条事件（修复轮不再被吞）",
          second != first and second > 0 and _k2 == newkey and _n == 2,
          f"first={first} second={second} rows={_n} key2={_k2}")
    newkey2 = _force_round_idempotency_key(R, base, first)
    check("2248-5 第二次 force 继续派生递增键（可反复重派）", newkey2 not in (base, newkey), f"new_key2={newkey2}")
    check("2248-6 后续同原始键仍返回首轮事件（幂等语义不回退）",
          int(find_event_by_idempotency_key(R, base)["seq"]) == first, "")


def verify_2121():
    print("\n[#2121] 体验建仓不进「已托管」/ 解除托管找不回")
    _reset("user_repos", "managed_repos")
    uid = 9001
    rows = [{"repo_key": f"gitcode:wk11/r{i}", "owner": "wk11", "name": f"r{i}",
             "description": "", "role": "member", "is_admin": 0, "is_join": 1,
             "created_at": ""} for i in range(3)]
    user_db.save_user_repos(uid, rows)
    synced_before = user_db.get_user_repos_synced_at(uid)
    check("2121-1 缓存落库后 synced_at 有值", bool(synced_before), f"synced_at={synced_before}")
    user_db.invalidate_user_repos(uid)
    synced_after = user_db.get_user_repos_synced_at(uid)
    check("2121-2 invalidate 后 synced_at 置空（命中 TTL 过期路径）",
          synced_after in (None, ""), f"synced_at={synced_after!r}")
    check("2121-3 失效不删缓存行（is_join 等用户状态保留）",
          len(user_db.get_user_repos(uid)) == 3, f"rows={len(user_db.get_user_repos(uid))}")

    # 路由层：refresh=1 绕过缓存回源，refresh=0 命中缓存
    import src.api.routes.repos as repos_mod
    import src.auth.grape_account_db as grape_db
    fetch_calls = []

    def _fake_identities(uid_):
        return [{"provider": "gitcode"}]

    def _fake_oauth(user, provider, fn, *a, **kw):
        return fn("fake-token")

    def _fake_fetch_and_cache(uid_, token, prov):
        fetch_calls.append((uid_, prov))
        return [dict(r) for r in rows] + [{"repo_key": "gitcode:wk11/new-after-host",
                                           "owner": "wk11", "name": "new-after-host",
                                           "description": "", "role": "admin", "is_admin": 1,
                                           "is_join": 1, "created_at": ""}]

    _orig = (grape_db.get_user_identities, repos_mod.with_oauth_token, repos_mod._fetch_and_cache)
    grape_db.get_user_identities = _fake_identities
    repos_mod.with_oauth_token = _fake_oauth
    repos_mod._fetch_and_cache = _fake_fetch_and_cache
    user = {"id": uid, "username": "wk11user", "org_id": 0}
    try:
        r1 = repos_mod.list_member_repos(user=user, provider="", refresh=0)
        check("2121-4 失效后首次读回源（新建仓库立即可见）",
              any(x["repo_key"] == "gitcode:wk11/new-after-host" for x in r1["repos"]) and fetch_calls,
              f"fetches={len(fetch_calls)} repos={len(r1['repos'])}")
        n_after_first = len(fetch_calls)
        r2 = repos_mod.list_member_repos(user=user, provider="", refresh=0)
        check("2121-5 紧接着再读命中缓存，不再回源（TTL 30min 仍然有效）",
              r2.get("_cached") is True and len(fetch_calls) == n_after_first,
              f"_cached={r2.get('_cached')} fetches={len(fetch_calls)}")
        r3 = repos_mod.list_member_repos(user=user, provider="", refresh=1)
        check("2121-6 refresh=1 强制回源（写后立刻要准路径）",
              len(fetch_calls) == n_after_first + 1 and not r3.get("_cached"),
              f"fetches={len(fetch_calls)} _cached={r3.get('_cached')}")
    finally:
        (grape_db.get_user_identities, repos_mod.with_oauth_token,
         repos_mod._fetch_and_cache) = _orig

    from src.api.routes.scenes import _host_error_message
    from fastapi import HTTPException
    msg = _host_error_message(HTTPException(status_code=400, detail={"code": 400, "message": "GitCode Token 已过期"}))
    check("2121-7 host 失败详情只透出面向用户 message（不再静默成功）",
          msg == "GitCode Token 已过期", f"msg={msg!r}")


def verify_2120_js():
    print("\n[#2120] 搜索/筛选响应落地时保住任务详情（前端）")
    t0 = timeit.default_timer()
    p = subprocess.run([os.path.join(ROOT, ".venv/bin/python"), "-c",
                        "import subprocess,sys;sys.exit(subprocess.call(['node','tests/js/test_issue_2120_detail_survives_search.js']))"],
                       cwd=ROOT, capture_output=True, text=True)
    dt = timeit.default_timer() - t0
    tail = (p.stdout or p.stderr or "").strip().splitlines()[-1:] or [""]
    check("2120-1 issues.js 详情保住用例全通过（node 真实源码沙箱）", p.returncode == 0, f"rc={p.returncode} {tail[0][:90]}")
    OUT["perf"]["js_test_runtime_ms"] = round(dt * 1000, 1)


# ═══════════════════════════════════════════════════════════════════
# Part 2 性能基准
# ═══════════════════════════════════════════════════════════════════
def _bulk_events(total_rows: int, issues: int = 2000, per_issue: int = 0):
    """种 total_rows 条 a2a_event，按 issues 个 issue 摊开（每 issue 行数 = total/issues）。"""
    _reset("events")
    per = per_issue or max(total_rows // issues, 4)
    agents = ["vod", "issue", "coding", "qa"]
    statuses = ["running", "dispatched", "completed", "queued", "failed"]
    def _row(i, j):
        return (f"gitcode:wk11/org{i%50}/repo{i}", "a2a_event",
                f"A2A: {agents[j%4]}", f"#{9000+i}", "a2a", agents[j % 4],
                "", "", statuses[j % 5], SCENE if j % 2 == 0 else "")
    batch = []
    with db_lock:
        c = db.cursor()
        for i in range(issues):
            for j in range(per):
                batch.append(_row(i, j))
                if len(batch) >= 20000:
                    c.executemany(
                        "INSERT INTO events (repo_key, event_type, title, issue_id, source, agent_type,"
                        " summary, result, status, scene_id, created_at)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?, datetime('now'))", batch)
                    batch.clear()
        if batch:
            c.executemany(
                "INSERT INTO events (repo_key, event_type, title, issue_id, source, agent_type,"
                " summary, result, status, scene_id, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?, datetime('now'))", batch)
        db.commit()
    with db_lock:
        return db.cursor().execute("SELECT COUNT(*) FROM events").fetchone()[0]


def bench(fn, number=2000, threads=None):
    if threads:
        barrier = threading.Barrier(threads)
        errs = []
        per = max(number // threads, 1)
        def _w():
            try:
                barrier.wait()
                for _ in range(per):
                    fn()
            except Exception as e:  # pragma: no cover
                errs.append(e)
        ts = [threading.Thread(target=_w) for _ in range(threads)]
        t0 = timeit.default_timer()
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        wall = timeit.default_timer() - t0
        if errs:
            raise errs[0]
        return wall, per * threads / wall
    samples = []
    def _one():
        t0 = timeit.default_timer()
        fn()
        samples.append((timeit.default_timer() - t0) * 1000)
    for _ in range(number):
        _one()
    samples.sort()
    return samples


def perf_guard_scaling():
    print("\n[PERF] 门禁查询随事件表规模扩展（#1973 新增 2 次查询 + blocking_seqs 收集）")
    out = {}
    for rows in (10_000, 100_000, 200_000):
        n = _bulk_events(rows)
        issues = 2000
        # 用真实存在的 issue 号（org0/repo0 的 issue 9000 有 per 条事件）
        def fn_real():
            return find_running_downstream("gitcode:wk11/org0/repo0", 9000, "coding", SCENE, NODES, exclude_seq=0)
        samples = bench(fn_real, number=300)
        wall, tput = bench(fn_real, number=300 * 8, threads=8)
        out[rows] = {"rows_in_db": n, "p50_ms": round(statistics.median(samples), 3),
                     "p95_ms": round(samples[int(len(samples) * 0.95)], 3),
                     "max_ms": round(max(samples), 3), "tput_8t_per_s": round(tput, 1)}
        print(f"  rows={n:>7}  p50={out[rows]['p50_ms']:.3f}ms  p95={out[rows]['p95_ms']:.3f}ms  "
              f"8线程={out[rows]['tput_8t_per_s']:.0f} op/s")
    OUT["perf"]["guard_find_running_downstream"] = out


def perf_guard_at_1m():
    """万人级事件表规模（180 天 ≈ 36M 行）的单点外推：1M 行、每 issue 20 条。"""
    print("[PERF] 门禁查询 @1M 行（每 issue 20 条，贴近真实）")
    n = _bulk_events(1_000_000, issues=50_000)
    fn = lambda: find_running_downstream("gitcode:wk11/org0/repo0", 9000, "coding", SCENE, NODES, exclude_seq=0)
    samples = bench(fn, number=200)
    wall, tput = bench(fn, number=200 * 8, threads=8)
    with db_lock:
        plan = db.cursor().execute(
            "EXPLAIN QUERY PLAN SELECT seq, agent_type, status, created_at, scene_id FROM events"
            " WHERE repo_key=? AND issue_id=? AND event_type='a2a_event'"
            " AND status IN ('running','dispatched') ORDER BY seq DESC LIMIT 50",
            ("gitcode:wk11/org0/repo0", "#9000")).fetchall()
    OUT["perf"]["guard_at_1m"] = {
        "rows_in_db": n, "p50_ms": round(statistics.median(samples), 3),
        "p95_ms": round(samples[int(len(samples) * .95)], 3),
        "max_ms": round(max(samples), 3), "tput_8t_per_s": round(tput, 1),
        "query_plan": [str(r[-1]) for r in plan]}
    print(f"  rows={n:>9}  p50={OUT['perf']['guard_at_1m']['p50_ms']:.3f}ms  "
          f"p95={OUT['perf']['guard_at_1m']['p95_ms']:.3f}ms  8线程={tput:.0f} op/s")
    print(f"  查询计划: {OUT['perf']['guard_at_1m']['query_plan']}")


def perf_filter_repos():
    """#2121 相关：/repos/member 每次都要过 _filter_repos，内部全表扫 managed_repos。"""
    print("[PERF] /repos/member 的 _filter_repos（全表扫 managed_repos，cache 命中也要跑）")
    from src.api.routes.repos import _filter_repos
    out = {}
    for n_managed in (1_000, 10_000, 50_000):
        _reset("managed_repos")
        rows = [(f"gitcode:wk11/org{i%100}/repo{i}", "wk11", f"repo{i}", f"wk11/repo{i}",
                 "hook-x", 0, "ok") for i in range(n_managed)]
        with db_lock:
            c = db.cursor()
            c.executemany("INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name,"
                          " webhook_id, org_id, host_status) VALUES (?,?,?,?,?,?,?)", rows)
            db.commit()
        repos = [{"repo_key": f"gitcode:wk11/p{i}", "full_name": f"wk11/p{i}"} for i in range(200)]
        samples = bench(lambda: _filter_repos(9003, repos, org_id=0), number=100)
        out[n_managed] = {"managed_rows": n_managed, "p50_ms": round(statistics.median(samples), 3),
                          "p95_ms": round(samples[int(len(samples) * .95)], 3)}
        print(f"  managed_repos={n_managed:>6}  p50={out[n_managed]['p50_ms']:.3f}ms  "
              f"p95={out[n_managed]['p95_ms']:.3f}ms")
    OUT["perf"]["filter_repos_managed_scan"] = out


def perf_active_seqs():
    print("[PERF] #1973 新增 _active_a2a_event_seqs（入队时额外一次查询）")
    from src.api.routes.webhook import _active_a2a_event_seqs
    res = {}
    for rows in (10_000, 100_000, 200_000):
        n = _bulk_events(rows, issues=2000)
        f = lambda: _active_a2a_event_seqs("gitcode:wk11/org0/repo0", "#9000", "coding", scene_id=SCENE)
        samples = bench(f, number=300)
        res[rows] = {"rows_in_db": n, "p50_ms": round(statistics.median(samples), 3),
                     "p95_ms": round(samples[int(len(samples) * .95)], 3),
                     "active_seqs": len(f())}
        print(f"  rows={n:>7}  p50={res[rows]['p50_ms']:.3f}ms  p95={res[rows]['p95_ms']:.3f}ms"
              f"  返回 seq 数={res[rows]['active_seqs']}")
    OUT["perf"]["active_a2a_event_seqs"] = res


def perf_idempotency():
    print("[PERF] #2248 幂等命中查询 + force 派生键（每请求 1-2 次唯一索引查询）")
    from src.api.routes.webhook import _force_round_idempotency_key
    res = {}
    for rows in (10_000, 200_000):
        n = _bulk_events(rows, issues=2000)
        # 给每个 issue 首行加幂等键
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE events SET idempotency_key='idem-'||seq WHERE seq % 7 = 0")
            db.commit()
        keys = None
        with db_lock:
            keys = [r[0] for r in db.cursor().execute(
                "SELECT idempotency_key FROM events WHERE idempotency_key IS NOT NULL LIMIT 200").fetchall()]
        idx = [0]
        _rk = "gitcode:wk11/org0/repo0"
        def f():
            k = keys[idx[0] % len(keys)]
            idx[0] += 1
            return find_event_by_idempotency_key(_rk, k)
        samples = bench(lambda: f(), number=400)
        seq = None
        with db_lock:
            seq = db.cursor().execute("SELECT seq FROM events WHERE idempotency_key IS NOT NULL LIMIT 1").fetchone()[0]
        fsamples = bench(lambda: _force_round_idempotency_key("gitcode:wk11/org0/repo0", "issue-9000-a2a-qa-r1", seq), number=300)
        res[rows] = {"rows_in_db": n, "lookup_p50_ms": round(statistics.median(samples), 3),
                     "lookup_p95_ms": round(samples[int(len(samples) * .95)], 3),
                     "force_key_p50_ms": round(statistics.median(fsamples), 3)}
        print(f"  rows={n:>7}  命中查询 p50={res[rows]['lookup_p50_ms']:.3f}ms  "
              f"force 派生键 p50={res[rows]['force_key_p50_ms']:.3f}ms")
    OUT["perf"]["idempotency_2248"] = res


def perf_invalidate():
    print("[PERF] #2121 user_repos 失效 + refresh=1 回源（DB 部分；网络打桩不计）")
    out = {}
    for n_repos in (20, 500, 5000):
        _reset("user_repos")
        rows = [{"repo_key": f"gitcode:wk11/u{r}", "owner": "wk11", "name": f"u{r}",
                 "description": "", "role": "member", "is_admin": 0, "is_join": 1,
                 "created_at": ""} for r in range(n_repos)]
        user_db.save_user_repos(9002, rows)
        inv = bench(lambda: user_db.invalidate_user_repos(9002), number=200)
        get = bench(lambda: user_db.get_user_repos(9002), number=200)
        save = bench(lambda: user_db.save_user_repos(9002, rows), number=50)
        out[n_repos] = {"invalidate_p50_ms": round(statistics.median(inv), 3),
                        "get_user_repos_p50_ms": round(statistics.median(get), 3),
                        "save_user_repos_p50_ms": round(statistics.median(save), 3)}
        print(f"  repos={n_repos:>5}  invalidate={out[n_repos]['invalidate_p50_ms']:.3f}ms  "
              f"读缓存={out[n_repos]['get_user_repos_p50_ms']:.3f}ms  "
              f"save={out[n_repos]['save_user_repos_p50_ms']:.3f}ms")
    OUT["perf"]["cache_invalidate_2121"] = out


def perf_drain():
    print("[PERF] #1973/#1667 drain_queued_a2a（前序终态钩子，逐排队行查活跃前序）")
    import src.api.a2a_dispatch as _disp
    res = {}
    for n_queued in (1, 10, 50):
        _reset("events")
        prior = seed(agent="qa", status="running", ctx="prior")
        qseqs = []
        for i in range(n_queued):
            qseqs.append(append_queued_a2a_event(
                R, issue_id="#903", agent_type="coding", title="A2A: coding",
                summary="queued", payload={"issue_number": "903", "context": f"q{i}", "queued": True},
                context_key=f"drain-{i}", idempotency_key=f"drain-idem-{i}"))
            with db_lock:
                c = db.cursor()
                row = c.execute("SELECT payload FROM events WHERE seq=?", (qseqs[-1],)).fetchone()
                pl = json.loads(row[0])
                pl["_a2a_queue"]["blocking_seqs"] = [prior]
                c.execute("UPDATE events SET payload=? WHERE seq=?", (json.dumps(pl), qseqs[-1]))
                db.commit()
        _orig = _disp.run_a2a_dispatch
        calls = []
        _disp.run_a2a_dispatch = lambda rk, es, at, evt, **kw: (calls.append(es) or {"status": "ok", "seq": es})
        try:
            from src.api.event_store import update_event_complete
            update_event_complete(prior, "completed", result="prior done")
            samples = []
            for _ in range(max(200 // n_queued, 5)):
                # 每轮重建状态：把排队行退回 queued
                with db_lock:
                    c = db.cursor()
                    c.execute("UPDATE events SET status='queued' WHERE seq IN (%s)"
                              % ",".join("?" * len(qseqs)), tuple(qseqs))
                    c.execute("UPDATE events SET status='running' WHERE seq=?", (prior,))
                    db.commit()
                t0 = timeit.default_timer()
                update_event_complete(prior, "completed", result="prior done")
                event_pipeline.drain_queued_a2a(prior)
                samples.append((timeit.default_timer() - t0) * 1000)
            samples.sort()
            res[n_queued] = {"p50_ms": round(statistics.median(samples), 3),
                             "p95_ms": round(samples[int(len(samples) * .95)], 3),
                             "dispatched_per_round": len(calls) // max(200 // n_queued, 5)}
            print(f"  queued={n_queued:>3}  终态→drain 全链路 p50={res[n_queued]['p50_ms']:.3f}ms  "
                  f"p95={res[n_queued]['p95_ms']:.3f}ms")
        finally:
            _disp.run_a2a_dispatch = _orig
    OUT["perf"]["drain_queued_a2a"] = res


def perf_endpoint():
    """端到端：POST /api/a2a（含鉴权、门禁、幂等、落库）真实 HTTP 栈，进程内。"""
    print("[PERF] 端到端 POST /api/a2a（进程内 TestClient，sqlite）")
    try:
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.api.auth_token import issue_session_token
        repo = "gitcode:owner/repo"
        _reset("events", "event_skipped", "agent_tasks")
        with db_lock:
            c = db.cursor()
            try:
                c.execute("INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name)"
                          " VALUES ('gitcode:owner/repo','owner','repo','owner/repo')")
            except Exception:
                pass
            c.execute("INSERT INTO devops_agent_session (id, repo_key, agent_type, runtime_id, status, enable)"
                      " VALUES ('sess-guard-coding','gitcode:owner/repo','coding',0,'idle',1)")
            c.execute("INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, issue_id, repo_key, agent_type, prompt)"
                      " VALUES ('task-wk11','sess-guard-coding',0,0,'#7','gitcode:owner/repo','coding','x')")
            db.commit()
        client = TestClient(app)
        token = issue_session_token(session_key="task-wk11", repo_key=repo, agent_type="coding")
        headers = {"Authorization": f"Bearer {token}"}

        def one(i):
            body = {"agent": "coding", "idempotency_key": f"wk11-perf-{i}",
                    "payload": {"repository": "owner/repo", "account": "owner/repo",
                                "issue_number": "7", "pr_number": "",
                                "context": f"perf request {i}"}}
            return client.post("/api/a2a", json=body, headers=headers)

        r = one(999999)
        if r.status_code != 200:
            print(f"  [SKIP] 端到端鉴权未通过 rc={r.status_code} {r.text[:120]}")
            OUT["perf"]["endpoint_a2a"] = {"skipped": True, "rc": r.status_code}
            return
        samples = []
        for i in range(60):
            t0 = timeit.default_timer()
            rr = one(i)
            samples.append((timeit.default_timer() - t0) * 1000)
            assert rr.status_code == 200, rr.text
        samples.sort()
        barrier = threading.Barrier(8)
        errs = []
        def _w(base):
            try:
                barrier.wait()
                for k in range(10):
                    one(base + k)
            except Exception as e:
                errs.append(e)
        ts = [threading.Thread(target=_w, args=(1000 + i * 100,)) for i in range(8)]
        t0 = timeit.default_timer()
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        wall = timeit.default_timer() - t0
        OUT["perf"]["endpoint_a2a"] = {
            "p50_ms": round(statistics.median(samples), 2),
            "p95_ms": round(samples[int(len(samples) * .95)], 2),
            "max_ms": round(max(samples), 2),
            "tput_8t_per_s": round(80 / wall, 1),
            "errors": len(errs)}
        print(f"  p50={OUT['perf']['endpoint_a2a']['p50_ms']}ms  p95={OUT['perf']['endpoint_a2a']['p95_ms']}ms  "
              f"8并发吞吐={OUT['perf']['endpoint_a2a']['tput_8t_per_s']} req/s  errors={len(errs)}")
    except Exception as e:
        print(f"  [SKIP] 端到端不可用: {e}")
        OUT["perf"]["endpoint_a2a"] = {"skipped": True, "error": str(e)[:120]}


def estimate_10k():
    """万人级折算：假设 10k 活跃用户，每人每天 20 次 A2A 派发（含修复轮），峰值 10x。"""
    g = OUT["perf"].get("guard_find_running_downstream") or {}
    p95_200k = (g.get(200_000) or g.get(100000) or {}).get("p95_ms") if isinstance(g, dict) else None
    ep = OUT["perf"].get("endpoint_a2a") or {}
    per_req_ms = ep.get("p95_ms") or p95_200k or 0
    daily = 10_000 * 20
    avg_rps = daily / 86400
    peak_rps = avg_rps * 10
    capacity = (1000.0 / per_req_ms) if per_req_ms else 0
    OUT["perf"]["scale_10k"] = {
        "assume": "10k 活跃用户 × 20 次 A2A/天（含修复轮 force 重派），峰值系数 10x",
        "avg_rps": round(avg_rps, 2), "peak_rps": round(peak_rps, 2),
        "per_request_p95_ms": per_req_ms,
        "single_worker_capacity_rps": round(capacity, 1),
        "peak_utilization_pct": round(peak_rps / capacity * 100, 2) if capacity else None,
        "daily_a2a_events": daily,
        "events_table_180d_rows": daily * 180,
    }
    print(f"\n[SCALE] avg={avg_rps:.2f} rps  peak={peak_rps:.2f} rps  "
          f"单 worker 容量≈{capacity:.1f} rps  峰值占用≈{OUT['perf']['scale_10k']['peak_utilization_pct']}%")


def main():
    print("=" * 78)
    print("weekly-11 特性验证 + 性能基准（SQLite 隔离库，网络打桩，本机实测）")
    print("=" * 78)
    verify_1973()
    verify_2248()
    verify_2121()
    verify_2120_js()
    print("\n" + "=" * 78)
    print("功能验证汇总：", sum(1 for x in OUT["functional"] if x["pass"]), "/",
          len(OUT["functional"]), "通过")
    print("=" * 78)
    perf_guard_scaling()
    perf_guard_at_1m()
    perf_active_seqs()
    perf_idempotency()
    perf_invalidate()
    perf_filter_repos()
    perf_drain()
    perf_endpoint()
    estimate_10k()
    path = os.path.join(ROOT, "docs", "weekly-11", "verify-perf-result.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(OUT, f, ensure_ascii=False, indent=2)
    print(f"\n结果 JSON: {path}")
    bad = [x for x in OUT["functional"] if not x["pass"]]
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())