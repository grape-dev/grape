# -*- coding: utf-8 -*-
"""架构闸 B2 第三轮：四个数值常量的微基准实测（evidence-v2）。

对象：
  1. _PERSISTED_BASELINE_SCAN_LIMIT = 500     （service.py 扫描上界）
  2. COMMENT_ATTACHMENT_PROXY_TTL = 600       （api_client.py 代理短 TTL）
  3. _COMMENT_FILE_CACHE_TTL = 300            （prompt_builder.py 缓存窗口）
  4. _PENDING_REDIRECT_TTL_HIT = 3600.0       （issues_center.py 命中缓存）

环境：本地 /root/wt-dev，.venv 串行，sqlite test_sessions.db，模拟数据，
网络打桩（VCS create_client / get_gitcode_token），不触生产/远端。
"""
import os
import sys
import time
import json
import statistics

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

RK = "gitcode:perf/repo"
OWNER, REPO, NUM = "perf", "repo", "77"
ERR_CODE = "BASELINE_MISMATCH"
ERR_REASON = "worktree-dirty"


def bench(name, fn, n):
    lat = []
    err = 0
    for i in range(n):
        t0 = time.perf_counter()
        ok = fn(i)
        lat.append(time.perf_counter() - t0)
        if ok is False:
            err += 1
    lat_sorted = sorted(lat)
    return {
        "name": name, "n": n, "errors": err,
        "mean_ms": round(statistics.mean(lat) * 1000, 3),
        "p95_ms": round(lat_sorted[min(int(0.95 * n), n - 1)] * 1000, 3),
        "total_ms": round(sum(lat) * 1000, 2),
    }


def fmt(r):
    return f"{r['name']}: n={r['n']} mean={r['mean_ms']}ms p95={r['p95_ms']}ms err={r['errors']}"


def setup_db():
    from src.api.db_setup import init_database
    from src.kernel.session_manager import db, db_lock
    init_database()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (RK,))
        c.execute("INSERT OR REPLACE INTO managed_repos "
                  "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
                  (RK, "perf", "repo", "perf/repo"))
        db.commit()
    from src.domains.runtime.issues_center import ensure_issue_task
    ensure_issue_task(RK, NUM, "perf issue", "perf benchmark issue")


# ---------- 实验 1：扫描上限 500（_PERSISTED_BASELINE_SCAN_LIMIT） ----------
def exp1():
    from src.kernel.session_manager import db, db_lock
    now = time.time()
    errs = json.dumps([{"error_code": ERR_CODE, "reason": ERR_REASON,
                        "message": "baseline mismatch"}])
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (RK,))
        # 满量 500 条失败记录（含 escalated 标记混入少量，模拟真实脏数据）
        for i in range(500):
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, skill_allow_user, "
                "prompt, attempts, repo_key, issue_id, status, created_at, "
                "completed_at, errors) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"scan-perf-{i}", f"sess-perf-{i}", "rt-perf", 0, "perf", 0, RK, f"#{NUM}",
                 "failed",
                 time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now - 3600 + i)),
                 time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now - 3000 + i)),
                 errs))
        db.commit()
    from src.domains.runtime.engine.service import _persisted_baseline_failure_stats
    r = bench("_persisted_baseline_failure_stats @500 rows full scan",
              lambda _i: _persisted_baseline_failure_stats(
                  RK, NUM, ERR_CODE, window=7200.0, reason=ERR_REASON), n=200)
    stats = _persisted_baseline_failure_stats(RK, NUM, ERR_CODE, 7200.0, reason=ERR_REASON)
    assert stats and stats["count"] == 500, stats
    return r


# ---------- 实验 2：代理 TTL 600s（COMMENT_ATTACHMENT_PROXY_TTL） ----------
def exp2():
    import src.domains.runtime.vcs.api_client as ac
    n = 10000
    r_sign = bench("sign_comment_attachment_proxy", lambda _i: ac.sign_comment_attachment_proxy(
        OWNER, REPO, "https://gitcode.com/user-attachments/files/11461441/spec.md"), n=n)
    exp, sig = ac.sign_comment_attachment_proxy(
        OWNER, REPO, "https://gitcode.com/user-attachments/files/11461441/spec.md")
    r_verify = bench("verify_comment_attachment_proxy (valid)",
                     lambda _i: ac.verify_comment_attachment_proxy(
                         OWNER, REPO,
                         "https://gitcode.com/user-attachments/files/11461441/spec.md",
                         exp, sig), n=n)
    r_forge = bench("verify_comment_attachment_proxy (forged sig)",
                    lambda _i: ac.verify_comment_attachment_proxy(
                        OWNER, REPO,
                        "https://gitcode.com/user-attachments/files/11461441/spec.md",
                        exp, "0" * 64), n=n)
    return r_sign, r_verify, r_forge


# ---------- 实验 3：缓存 TTL 300s（_COMMENT_FILE_CACHE_TTL） ----------
def exp3():
    import src.domains.runtime.vcs.api_client as ac
    import src.domains.mgmt.public as mgp
    from src.domains.runtime import issues_center as ic
    import src.kernel.prompt_builder as pb

    DOWNLOAD_MS = 50.0  # 打桩模拟单次远端下载往返（含鉴权 + 传输）

    class _SlowFakeClient:
        def list_issue_comments(self, num):
            return comments
        def download_user_attachment_file(self, url, max_size=0, timeout=0):
            time.sleep(DOWNLOAD_MS / 1000.0)
            return {"content": b"perf" * 64, "size": 256, "content_type": "text/markdown"}

    _real_cc, _real_tok = ac.create_client, mgp.get_gitcode_token
    ac.create_client = lambda repo_key, token: _SlowFakeClient()
    mgp.get_gitcode_token = lambda repo_key=None: "fake-perf-token"
    comments = [{"id": "701", "body":
                 "见 https://gitcode.com/user-attachments/files/11461441/spec.md"}]
    try:
        # 冷路径：缓存 + 转存幂等态（元数据清单 + 归档文件）全部清空，
        # 每次真实走鉴权下载（含 50ms 模拟网络）
        meta_path = os.path.abspath(os.path.join(
            ic.WORKSPACE_DIR, "..", "data", ic._COMMENT_ATTACHMENT_META_OBJECT,
            OWNER, REPO, f"{NUM}.json"))
        attach_dir = ic._attach_base_dir(OWNER, REPO, str(NUM))

        def cold(i):
            pb._COMMENT_FILE_CACHE.pop((RK, str(NUM)), None)
            for p in (meta_path,):
                if os.path.isfile(p):
                    os.remove(p)
            if os.path.isdir(attach_dir):
                for f in os.listdir(attach_dir):
                    os.remove(os.path.join(attach_dir, f))
            out = pb._collect_comment_files_for_injection(
                RK, OWNER, REPO, str(NUM), "coding")
            return out != ""
        r_cold = bench("cold: full collect+auth download+transfer per call "
                       "(50ms simulated download)", cold, n=30)
        # 热路径：缓存命中（TTL 窗口内复用）
        pb._COMMENT_FILE_CACHE.pop((RK, str(NUM)), None)
        pb._collect_comment_files_for_injection(RK, OWNER, REPO, str(NUM), "coding")

        def warm(i):
            out = pb._collect_comment_files_for_injection(
                RK, OWNER, REPO, str(NUM), "coding")
            return out != ""
        r_warm = bench("warm: cache hit within TTL", warm, n=200)
        # 半冷路径（真实更常见）：进程内缓存失效但转存幂等命中（无下载）
        def semi(i):
            pb._COMMENT_FILE_CACHE.pop((RK, str(NUM)), None)
            out = pb._collect_comment_files_for_injection(
                RK, OWNER, REPO, str(NUM), "coding")
            return out != ""
        r_semi = bench("semi-cold: cache expired but transfer idempotent (no download)",
                       semi, n=200)
        return r_cold, r_warm, r_semi, DOWNLOAD_MS
    finally:
        ac.create_client, mgp.get_gitcode_token = _real_cc, _real_tok


# ---------- 实验 4：命中缓存 TTL 3600s（_PENDING_REDIRECT_TTL_HIT） ----------
def exp4():
    from src.domains.runtime import issues_center as ic
    import uuid
    fname = "perf-" + uuid.uuid4().hex + ".md"
    base = ic._attach_base_dir(OWNER, REPO, "")
    # 构造 50 个 issue 归档目录的本地存储（模拟单仓归档规模，重算需全量扫描）
    for d in range(1, 51):
        os.makedirs(os.path.join(base, str(d * 11)), exist_ok=True)
    fpath = os.path.join(base, "44", fname)
    with open(fpath, "wb") as f:
        f.write(b"perf" * 64)

    def cold(i):
        ic._PENDING_REDIRECT_CACHE.clear()
        t = ic.resolve_pending_attachment_redirect(OWNER, REPO, fname)
        return bool(t)
    r_cold = bench("cold: resolve_pending_attachment_redirect full rescan "
                   "(50 archive dirs, local storage)", cold, n=100)
    ic._PENDING_REDIRECT_CACHE.clear()
    ic.resolve_pending_attachment_redirect(OWNER, REPO, fname)

    def warm(i):
        t = ic.resolve_pending_attachment_redirect(OWNER, REPO, fname)
        return bool(t)
    r_warm = bench("warm: cache hit within TTL_HIT=3600s", warm, n=200)
    return r_cold, r_warm


def main():
    setup_db()
    results = []
    print("== 实验 1：扫描上限 500 ==")
    r1 = exp1(); print(fmt(r1)); results.append(r1)
    print("== 实验 2：代理 TTL 600s ==")
    r2s, r2v, r2f = exp2()
    for r in (r2s, r2v, r2f):
        print(fmt(r)); results.append(r)
    print("== 实验 3：缓存 TTL 300s ==")
    r3c, r3w, r3s, dl_ms = exp3()
    print(fmt(r3c)); print(fmt(r3w)); print(fmt(r3s)); results += [r3c, r3w, r3s]
    print("== 实验 4：命中缓存 TTL 3600s ==")
    r4c, r4w = exp4()
    print(fmt(r4c)); print(fmt(r4w)); results += [r4c, r4w]
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "numeric_measure_raw.json"), "w") as f:
        json.dump(results, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
