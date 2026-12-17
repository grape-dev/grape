"""任务子进程活动探针（Issue #6466）。

停摆检测只看 CLI 输出/事件时，agent 在等待 ``npm install`` 等子进程期间没有新的
工具回执，会被误判停摆。本探针以 ``GRAPE_TASK_ID`` 为锚点扫描
``/proc``，把任务根进程及其继承同一环境的子进程 CPU tick 增量视为「子进程活跃」，
供停摆扫描在无有效进展时跳过本轮回炉。

只做本机 Linux 探测；探测关闭、无匹配进程、/proc 不可读或采样异常一律返回
``False``，保持旧判据。任务总超时仍由 timeout sweep 收口，本探针不延长任务寿命。
"""
from __future__ import annotations

import os
import threading
import time

from src.kernel.config import log

_TASK_ENV_KEY = b"GRAPE_TASK_ID="

# 五源注释（pending-values 登记：docs/issue-6583/pending-values.md）：
#   1. 取值来源：本批新增（Issue #6466 子进程活动探针），非既有配置迁移
#   2. 上游约束：无——本服务自管；无 env 覆盖，改值须发版
#   3. 影响面：子进程活动采样的缓存有效期；窗口内复用上次 tick 快照判定
#      活跃，过期后重新全量扫描 /proc
#   4. 回退路径：无 env 覆盖——模块导入期常量，改值须发版
#   5. 定案证据：<undecided: 需要任务子进程活动采样结果在任务期内的有效
#      时长实测来收敛 TTL（过短→频繁全量 /proc 扫描开销，
#      过长→陈旧快照误判活跃）>
_SAMPLE_TTL_SECONDS = 900

# 五源注释（pending-values 登记：docs/issue-6583/pending-values.md）：
#   1. 取值来源：本批新增（Issue #6466 子进程活动探针），非既有配置迁移
#   2. 上游约束：无——本服务自管
#   3. 影响面：首次观测时的短间隔重采样等待时长；过短 tick 增量不可区分
#      噪声，过长阻塞停摆扫描线程
#   4. 回退路径：env `CHILD_ACTIVITY_SAMPLE_SECONDS` 可覆盖
#   5. 定案证据：<undecided: 需要子进程 CPU tick 在短间隔内的增量分布实测
#      来收敛采样间隔（过短→tick 增量低于时钟分辨率误判无活动，
#      过长→阻塞停摆判定线程）>
_SAMPLE_INTERVAL_SECONDS = float(os.environ.get("CHILD_ACTIVITY_SAMPLE_SECONDS", "0.2"))
_CACHE: dict[str, tuple[float, int]] = {}
_CACHE_LOCK = threading.Lock()


def _enabled() -> bool:
    raw = str(os.environ.get("CHILD_ACTIVITY_PROBE", "1") or "").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _read_stat(pid: str):
    """返回 ``(state, utime, stime)``；读不到返回 None。

    ``/proc/<pid>/stat`` 的 comm 可含空格与括号，必须从最后一个 ``)`` 之后切分，
    否则字段整体错位（第 14/15 字段分别是 utime/stime）。
    """
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            raw = fh.read(4096)
    except OSError:
        return None
    try:
        tail = raw.rsplit(b")", 1)[1].split()
        if len(tail) < 13:
            return None
        state = tail[0].decode("ascii", "replace")
        utime = int(tail[11])
        stime = int(tail[12])
        return state, utime, stime
    except (ValueError, IndexError):
        return None


def _has_task_env(pid: str, task_id: str) -> bool:
    try:
        with open(f"/proc/{pid}/environ", "rb") as fh:
            raw = fh.read(65536)
    except OSError:
        return False
    needle = _TASK_ENV_KEY + str(task_id).encode("utf-8", "replace")
    return needle in raw.split(b"\0")


def _task_snapshot(task_id: str) -> tuple[int, bool]:
    """返回 ``(总 CPU tick, 是否有进程处于 R)``。"""
    total_ticks = 0
    has_running = False
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        if not _has_task_env(name, task_id):
            continue
        stat = _read_stat(name)
        if not stat:
            continue
        state, utime, stime = stat
        total_ticks += utime + stime
        if state == "R":
            has_running = True
    return total_ticks, has_running


def child_activity_active(task_id, now_epoch=None) -> bool:
    """任务是否仍有子进程活动（CPU 推进或处于可运行态）。"""
    tid = str(task_id or "").strip()
    if not tid or not _enabled() or not os.path.isdir("/proc"):
        return False
    now = time.time() if now_epoch is None else float(now_epoch)
    try:
        ticks, running = _task_snapshot(tid)
    except Exception as e:  # noqa: BLE001 - 探测失败按无活动处理
        log.debug(f"child_activity: snapshot failed task={tid}: {e}")
        return False
    if not ticks and not running:
        return False

    with _CACHE_LOCK:
        previous = _CACHE.get(tid)
        _CACHE[tid] = (now, ticks)
        # 机会式清理，避免长期运行积累已结束任务。
        if len(_CACHE) > 4096:
            cutoff = now - _SAMPLE_TTL_SECONDS
            for key, (sample_at, _) in list(_CACHE.items()):
                if sample_at < cutoff:
                    _CACHE.pop(key, None)

    if previous and 0 <= now - previous[0] <= _SAMPLE_TTL_SECONDS:
        return ticks > previous[1] or running

    # 首次观测（任务刚被判无进展）：做一次短间隔重采样，用 tick 增量而不是
    # 进程存在性判定，避免把挂死的子进程误当成有进展。
    if _SAMPLE_INTERVAL_SECONDS > 0:
        time.sleep(_SAMPLE_INTERVAL_SECONDS)
        try:
            ticks2, running2 = _task_snapshot(tid)
        except Exception as e:  # noqa: BLE001 - 二次采样失败退回首样本
            log.debug(f"child_activity: resample failed task={tid}: {e}")
            return running
        with _CACHE_LOCK:
            _CACHE[tid] = (time.time(), ticks2)
        return ticks2 > ticks or running2
    return running