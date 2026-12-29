"""进程 fd 表与 RLIMIT_NOFILE 的单一实现（Issue #6868）。

worker 指标（`observability.process_fd`）与事故现场诊断（`scripts/diag/fd_snapshot`）读的是
同一张 `/proc/<pid>/fd` 表，也要用同一条「列目录自己占一个 fd」的口径：读自身时列表里多出的
那一条是本次 `listdir` 的描述符，占用与分类都要减掉；读别的进程时表里没有这一条，减掉会低估。
两处各写一份必然漂移——一处按末条裁、一处按计数减一，types/top 与 gauge 就会差 1 个 fd。

`listdir` 返回时该描述符已关闭，`readlink` 读不到目标（空串），因此在本进程视角下它固定落在
`other` 桶：占用减一、`other` 桶也减一，两者才一致。

`resource` 模块只在 Linux 存在：`load_resource()` 是唯一兜底点，rlimit 与指标模块共用，
不各自写 try/except，也不在 Windows 上因 ImportError 打断导入。
"""
from __future__ import annotations

import os


def load_resource():
    """`resource` 模块；平台不提供时返回 None（调用方据此走 unsupported 分支）。"""
    try:
        import resource
    except Exception:
        return None
    return resource


def is_self_view(pid) -> bool:
    """目标 pid 是否就是本进程（`self` 或当前 pid）。只有这种视角才有列表描述符。"""
    if str(pid) == "self":
        return True
    try:
        return int(pid) == os.getpid()
    except (TypeError, ValueError):
        return False


def read_fd_targets(proc_root: str = "/proc", pid: str = "self"):
    """`/proc/<pid>/fd` 每个条目的符号链接目标；表不可读返回 None。

    读不到的条目保留空串（调用方计入 `other`）。口径调整不在这里做——保留原始表，
    由 `fd_count` / `drop_listing_descriptor` 按同一规则扣除，避免两个消费方各裁一处。
    """
    fd_dir = os.path.join(proc_root, str(pid), "fd")
    try:
        names = os.listdir(fd_dir)
    except OSError:
        return None
    targets = []
    for name in names:
        try:
            targets.append(os.readlink(os.path.join(fd_dir, name)))
        except OSError:
            targets.append("")
    return targets


def fd_count(targets, pid) -> int:
    """表条目对应的真实占用；读自身时扣掉本次列表的描述符。"""
    if not targets:
        return 0
    return max(len(targets) - 1, 0) if is_self_view(pid) else len(targets)


def read_fd_count(proc_root: str = "/proc", pid: str = "self") -> int:
    """列 `/proc/<pid>/fd` 得到占用；表不可读返回 -1（调用方据此跳过采样）。"""
    targets = read_fd_targets(proc_root=proc_root, pid=pid)
    if targets is None:
        return -1
    return fd_count(targets, pid)


def drop_listing_descriptor(counts: dict, targets, pid) -> None:
    """从类型计数里扣掉列表描述符那一条（就地修改）。

    该描述符在 `listdir` 返回时已关闭，`readlink` 读不到目标，落在 `other`；因此读自身时
    只对 `other` 桶减一。它与 `fd_count` 的减一是同一条口径，两者相加才等于真实占用。
    """
    if not targets or not is_self_view(pid):
        return
    if counts.get("other", 0) > 0:
        counts["other"] -= 1


def read_nofile_limits(getrlimit=None, resource=None) -> tuple:
    """`(soft, hard)`；取不到返回 `(-1, -1)`，调用方据此跳过 ratio。"""
    resource = resource or load_resource()
    if resource is None:
        return (-1, -1)
    getrlimit = getrlimit or getattr(resource, "getrlimit", None)
    if getrlimit is None:
        return (-1, -1)
    try:
        soft, hard = getrlimit(resource.RLIMIT_NOFILE)
        return int(soft), int(hard)
    except Exception:
        return (-1, -1)
