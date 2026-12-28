"""fd 占用快照/曲线：按目标类型分组计数 + 上限/占比 + 可选连接状态（Issue #6868）。

事故现场需要回答的是「泄漏还是突发堆积」：只给总数无法区分长跑进程缓慢累积的 socket/pipe
与连接风暴带来的 socket 尖峰。本工具按 fd 目标类型分组（socket/pipe/anon_inode/regular/
deleted/other）并列出 Top 目标，`--interval/--count` 产出行式 JSON 序列，便于采一条曲线。

上限读 `/proc/<pid>/limits` 的 `Max open files` 行（与 `prlimit` 一致），因此对任意 pid 可用；
`--ss` 额外汇总 `ss -tanp` 的连接状态，用于判断堆积是否来自上游连接。

用法：
    python scripts/diag/fd_snapshot.py                       # 自身一次快照
    python scripts/diag/fd_snapshot.py --pid 1234 --json
    python scripts/diag/fd_snapshot.py --pid 1234 --interval 10 --count 60
    python scripts/diag/fd_snapshot.py --pid 1234 --ss
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from collections import Counter

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.kernel.fd_probe import (
    drop_listing_descriptor,
    fd_count,
    read_fd_targets,
)

FD_TYPES = ("socket", "pipe", "anon_inode", "regular", "deleted", "other")


def _env_top_targets(default: int = 5) -> int:
    import os
    raw = (os.environ.get("GRAPE_FD_SNAPSHOT_TOP_TARGETS") or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


_TOP_TARGETS = _env_top_targets()


def classify_target(target: str) -> str:
    """fd 符号链接目标 → 类型；`deleted` 优先于 regular（已删除但仍被持有的文件）。"""
    if not target:
        return "other"
    if target.startswith("socket:"):
        return "socket"
    if target.startswith("pipe:"):
        return "pipe"
    if target.startswith("anon_inode:"):
        return "anon_inode"
    if target.startswith("/"):
        return "deleted" if target.endswith(" (deleted)") else "regular"
    return "other"


def read_limits(limits_path: str) -> dict:
    """解析 `/proc/<pid>/limits` 的 `Max open files` 行 → {"soft","hard"}；缺行给 -1。"""
    try:
        with open(limits_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.startswith("Max open files"):
                    continue
                parts = line.split()
                try:
                    soft = -1 if parts[3] == "unlimited" else int(parts[3])
                    hard = -1 if parts[4] == "unlimited" else int(parts[4])
                except (IndexError, ValueError):
                    return {"soft": -1, "hard": -1}
                return {"soft": soft, "hard": hard}
    except OSError:
        return {"soft": -1, "hard": -1}
    return {"soft": -1, "hard": -1}


def summarize_types(targets: list, pid: str = "self") -> dict:
    """按类型计数，所有类型都给键（0 也出现，便于画曲线时对齐序列）。

    读自身时表里含本次列表的描述符：占用与 `other` 桶各减一，与 `fd_count` 同口径。
    """
    counts = Counter(classify_target(t) for t in targets)
    drop_listing_descriptor(counts, targets, pid)
    return {name: counts.get(name, 0) for name in FD_TYPES}


def top_targets(targets: list, limit: int = _TOP_TARGETS) -> list:
    """出现次数最多的目标：`socket:[123]`/`pipe:[456]` 归并为 `socket:[N]`/`pipe:[N]`，
    否则同一族目标会被 inode 号拆散成每条计数 1，看不出堆积集中在哪一类。"""
    def _normalize(target: str) -> str:
        base, sep, rest = target.partition(":")
        if sep and rest.startswith("[") and rest.endswith("]") and rest[1:-1].isdigit():
            return f"{base}:[N]"
        if target.startswith("/") and target.endswith(" (deleted)"):
            return target[: -len(" (deleted)")]
        return target

    top = Counter(_normalize(t) for t in targets if t)
    return [{"target": name, "count": count} for name, count in top.most_common(limit)]


def socket_states() -> dict:
    """`ss -tanp` 的连接状态计数（含进程归属，与 plan 一致）；`ss` 不可用时给空字典。"""
    try:
        proc = subprocess.run(["ss", "-tanp"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return {}
    if proc.returncode != 0:
        return {}
    states = Counter()
    for line in proc.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 1:
            states[parts[0]] += 1
    return dict(states)


def sample(pid: str = "self", proc_root: str = "/proc", include_ss: bool = False) -> dict:
    """一次快照：占用、上限、占比、类型分布、Top 目标（+ 可选连接状态）。"""
    targets = read_fd_targets(proc_root=proc_root, pid=pid) or []
    limits = read_limits(os.path.join(proc_root, str(pid), "limits"))
    open_count = fd_count(targets, pid)
    soft = limits["soft"]
    out = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "pid": str(pid),
        "open": open_count,
        "soft_limit": soft,
        "hard_limit": limits["hard"],
        "ratio": round(open_count / soft, 4) if soft > 0 else 0,
        "types": summarize_types(targets, pid),
        "top": top_targets(targets),
    }
    if include_ss:
        out["socket_states"] = socket_states()
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="fd 占用快照/曲线（Issue #6868）")
    ap.add_argument("--pid", default="self", help="目标 pid（默认 self）")
    ap.add_argument("--proc-root", default="/proc", help="proc 根（测试可注入）")
    ap.add_argument("--json", action="store_true", help="输出 JSON（默认人类可读）")
    ap.add_argument("--interval", type=float, default=0.0, help="采样间隔秒（0 = 单次）")
    ap.add_argument("--count", type=int, default=1, help="采样次数（interval>0 时生效）")
    ap.add_argument("--ss", action="store_true", help="附带 ss -tanp 连接状态汇总")
    args = ap.parse_args(argv)

    times = args.count if args.interval > 0 else 1
    times = max(times, 1)
    for index in range(times):
        snap = sample(pid=args.pid, proc_root=args.proc_root, include_ss=args.ss)
        if args.json or args.interval > 0:
            print(json.dumps(snap, ensure_ascii=False), flush=True)
        else:
            print(_human(snap), flush=True)
        if index + 1 < times:
            time.sleep(args.interval)
    return 0


def _human(snap: dict) -> str:
    types = ", ".join(f"{name}={count}" for name, count in snap["types"].items())
    lines = [
        f"pid={snap['pid']} open={snap['open']} soft={snap['soft_limit']} "
        f"hard={snap['hard_limit']} ratio={snap['ratio']}",
        f"types: {types}",
    ]
    for item in snap["top"]:
        lines.append(f"  {item['count']:>6}  {item['target']}")
    if snap.get("socket_states"):
        lines.append("socket states: " + ", ".join(
            f"{state}={count}" for state, count in sorted(snap["socket_states"].items())))
    return "\n".join(lines)


if __name__ == "__main__":
    sys.exit(main())
