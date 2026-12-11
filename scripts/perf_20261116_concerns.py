"""Micro benchmarks for the 2026-11-16 acceptance batch (untracked evidence).

Covers the five hot helpers touched by the reviewed features, then converts
the numbers into a 10k-user / day scale estimate.
"""
import json
import statistics
import sys
import time

sys.path.insert(0, "/root/grape-oss")

from src.api.event_store import append_event, find_terminal_event_replay, update_event_complete
from src.api.merge_readiness import evaluate_merge_readiness
from src.api.pipeline_status import extract_failed_node
from src.api.issues_center import _next_is_last_node
from src.domains.runtime.routes.webhook import _node_id
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:perf1116/r"

DETAIL = {
    "mergeable": True, "can_merge_check": True, "approval_reviewers": [{"id": 1}],
    "mergeable_state": {"approval_reviewers_required_passed": True,
                        "merge_request_switch": {"approval_required_reviewers_count": 1},
                        "approval_approvers_required_passed": True,
                        "approval_approvers_result": 2},
}
NODES = [{"id": "vod", "name": "需求分析", "next": "issue"},
         {"id": "issue", "name": "方案设计", "next": "coding"},
         {"id": "coding", "name": "编码", "next": "qa"},
         {"id": "qa", "name": "评审", "next": "sre"},
         {"id": "sre", "name": "发布", "next": "done"}]
STATUSES = [0, 2, 3, 0, 0]


def bench(fn, n=3000):
    ts = []
    for _ in range(n):
        t = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t) * 1e6)
    ts.sort()
    return statistics.mean(ts), ts[len(ts) // 2], ts[int(len(ts) * 0.95)]


def seed():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:perf1116/%'")
        c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:perf1116/%'")
        db.commit()
    seq = append_event(repo_key=REPO, event_type="a2a_event", title="A2A: coding",
                       issue_id="#1", source="a2a", agent_type="coding", summary="perf",
                       payload={"issue_number": "1", "fingerprint": "fp"}, status="running",
                       idempotency_key="")
    update_event_complete(seq, "completed", result="ok")
    return seq


def main():
    seq = seed()
    rows = [
        ("evaluate_merge_readiness", bench(lambda: evaluate_merge_readiness(DETAIL, "gitcode"))),
        ("find_terminal_event_replay", bench(lambda: find_terminal_event_replay(REPO, event_seq=seq))),
        ("extract_failed_node", bench(lambda: extract_failed_node(NODES, STATUSES))),
        ("_next_is_last_node", bench(lambda: [_next_is_last_node(n["next"]) for n in NODES])),
        ("_node_id x5", bench(lambda: [_node_id(n) for n in NODES])),
    ]
    print(f"{'function':32s} {'mean':>9s} {'p50':>9s} {'p95':>9s}  (us/call)")
    for name, (mean, p50, p95) in rows:
        print(f"{name:32s} {mean:9.3f} {p50:9.3f} {p95:9.3f}")

    # 10k users/day scale
    mean = dict(rows)
    daily = {
        "merge_readiness (pulls get)": (40000, mean["evaluate_merge_readiness"][0]),
        "terminal replay check (a2a)": (200000, mean["find_terminal_event_replay"][0]),
        "failed node extract (detail)": (60000, mean["extract_failed_node"][0]),
        "last node predicate": (60000, mean["_next_is_last_node"][0]),
    }
    print("\n10k users/day estimate (one core = 1e6 us/s):")
    total_s = 0.0
    for k, (calls, us) in daily.items():
        s = calls * us / 1e6
        total_s += s
        print(f"  {k:34s} calls/day={calls:>7d}  cpu={s:7.2f}s  ({s/86400*100:.4f}% of a core)")
    print(f"  total={total_s:.2f}s/day; with 10x peak burst = {total_s*10/3600:.3f}s/hour")

    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:perf1116/%'")
        c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:perf1116/%'")
        db.commit()


if __name__ == "__main__":
    main()