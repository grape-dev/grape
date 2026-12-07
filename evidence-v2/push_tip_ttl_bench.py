"""MR !3108 Issue #5204: push→tip 可见性延迟微基准（本地模拟）。

方法：裸仓+工作克隆在本机文件系统上模拟 provider 侧「push 投递后分支 tip 可查询」。
每次迭代：追加提交并 push，随后立即 git ls-remote 解析 tip，测量 push 完成→
ls-remote 返回该新 tip 的时间（不可见则轮询直至可见，计为滞后）。采样 100 次。
本地文件系统为传播下界（真实 provider 网络/缓存只增不减），结论口径=「下界实测 +
平台经验上界」，如实标注模拟环境。
"""
import subprocess
import time
import os
import tempfile
import json

N_SAMPLES = 100
tmp = tempfile.mkdtemp(prefix="ttl_bench_")
bare = os.path.join(tmp, "bare.git")
work = os.path.join(tmp, "work")


def sh(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


sh(tmp, "init", "--bare", bare)
sh(tmp, "clone", bare, work)
sh(work, "config", "user.email", "b@local")
sh(work, "config", "user.name", "b")

latencies = []
lsremote_times = []
for i in range(N_SAMPLES):
    with open(os.path.join(work, "f.txt"), "a") as f:
        f.write(f"line {i}\n")
    sh(work, "add", "-A")
    sh(work, "commit", "-m", f"c{i}", "-q")
    # 本地 tip（push 前）
    local_tip = sh(work, "rev-parse", "HEAD").stdout.strip()
    t0 = time.perf_counter()
    sh(work, "push", "-q", "origin", "HEAD:refs/heads/main")
    t_push_done = time.perf_counter()
    # push 完成后立即查询远端 tip
    visible_after = None
    for _ in range(50):
        out = sh(tmp, "ls-remote", bare, "refs/heads/main").stdout.split()
        remote_tip = out[0] if out else None
        if remote_tip == local_tip:
            visible_after = time.perf_counter()
            break
        time.sleep(0.005)
    t1 = time.perf_counter()
    if visible_after is None:
        latencies.append(None)
    else:
        latencies.append((visible_after - t_push_done) * 1000.0)  # ms
    lsremote_times.append((t1 - t_push_done) * 1000.0)

vals = sorted(v for v in latencies if v is not None)


def pct(p):
    if not vals:
        return None
    k = max(0, int(len(vals) * p / 100) - 1)
    return vals[min(k, len(vals) - 1)]


result = {
    "samples": N_SAMPLES,
    "visible_count": len(vals),
    "invisible_count": N_SAMPLES - len(vals),
    "latency_ms_min": round(vals[0], 3) if vals else None,
    "latency_ms_p50": round(pct(50), 3),
    "latency_ms_p95": round(pct(95), 3),
    "latency_ms_max": round(vals[-1], 3) if vals else None,
    "single_lsremote_query_ms_p95": round(sorted(lsremote_times)[int(len(lsremote_times) * 0.95) - 1], 3),
    "environment": "local filesystem git (bare+clone), serial push then immediate ls-remote poll",
}
print(json.dumps(result, indent=2))
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                      "push_tip_ttl_raw.json"), "w") as f:
    json.dump(result, f, indent=2)
sh(tmp, "rm", "-rf", tmp) if False else None
