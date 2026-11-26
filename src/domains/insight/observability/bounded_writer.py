"""有界队列 + daemon 攒批落库（拒绝事实台账共用的**唯一**写线程实现）。

Issue #3750 的 webhook 验签拒绝台账与 Issue #3751 的 runtime 凭据拒绝台账是同一种失效形态：
写入点在请求路径（403 / 401 拒绝分支）上——**绝不能同步落库**，否则库慢会直接拖慢拒绝判定，
库错更会把一次拒绝变成 500；但诊断数据又要能按时间窗口聚合。本模块把
「有界队列 → daemon 线程 → executemany 批量落库」收成唯一实现，各台账只提供自己的
`insert_sql` 与行构造。

三条硬约束（与 #3750 验收口径一致）：

1. `enqueue()` 只做 `put_nowait`：队满丢弃并计数，**绝不阻塞调用方、绝不抛**；
2. 后台线程每批 ≤ `batch_size`，1 秒或攒满即写；写失败只记日志、不重试轰炸；
3. `sync` 模式（`OBS_*_REJECTS=sync`：测试与无法起后台线程的环境）直接同步落库，
   SQL 出口与队列 writer 共用 `write_rows()`，口径不漂移。
"""

from __future__ import annotations

import os
import queue
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

from src.kernel.config import log

#: 队列上限：宁可丢诊断行，也不在请求路径上排队。1024 行 × 单行 ~200B ≈ 200KB 内存，
#: 相对一次拒绝突发（单请求 1 行）留 3 个数量级余量；峰值 QPS 未实测 →
#: <undecided: 拒绝峰值 QPS 与突发行数实测>。
QUEUE_MAXSIZE = 1024
#: 单批落库上限：executemany 一批 100 行 = SQLite/MySQL 各一次往返；批量再大对
#: 单行 200B 的诊断行无收益。落库吞吐未实测 →
#: <undecided: 单批 100 行的落库耗时实测>。
BATCH_SIZE = 100


def writer_mode(env_name: str) -> tuple:
    """读取写入模式开关 → `(db_enabled, sync_mode)`。

    `1`（默认）= 有界队列 + 后台线程；`sync` = 同步落库；`0` = 整体关闭（只留调用方日志）。
    模式在 import 期读取（测试由 conftest 在导入前设置环境变量）。
    """
    mode = os.environ.get(env_name, "1").strip().lower()
    return (mode not in ("0", "false", "no"), mode == "sync")


class BoundedRowWriter:
    """有界队列 + 后台攒批落库。

    - `enqueue()` 只做 `put_nowait`，队满丢弃并计数：**绝不阻塞调用方**
    - 后台 daemon 线程每批 ≤ `batch_size` 行，1s 或攒满即写；写失败只记日志，不重试轰炸

    子类/调用方只负责构造行（`tuple`）与 `insert_sql`；本类不发 SQL 之外的任何业务判定。
    """

    def __init__(self, label: str, insert_sql: str, maxsize: int = QUEUE_MAXSIZE,
                 batch_size: int = BATCH_SIZE, db_domain: str = "insight",
                 thread_name: str = "", uuid_id: bool = False) -> None:
        self.label = label
        self._insert_sql = insert_sql
        self._batch_size = max(1, int(batch_size))
        self._db_domain = db_domain
        self._thread_name = thread_name or f"{label}-writer"
        #: A12（PR #2157 架构复审）：拒绝台账的主键是字符串 UUID，由写入方在落库前
        #: 生成 `uuid4().hex`（32 位，跨实例/分库不撞号）——`uuid_id=True` 时每行
        #: 自动在最前面补一列 id；insert_sql 需自带 `id` 列且列序在最前。
        self._uuid_id = bool(uuid_id)
        self.q: "queue.Queue" = queue.Queue(maxsize=max(1, int(maxsize)))
        self.written = 0
        self.dropped = 0
        self.failed = 0
        #: 入队成功数 / 已完成落库数——`flush()` 以两者相等为排空判据（队列 empty 不等于
        #: 已落库：writer 取出批次后队列就空了，落库还在途）
        self._enqueued = 0
        self._processed = 0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name=self._thread_name, daemon=True)
        self._thread.start()

    # ---------------------------------------------------------------- 写入

    def write_rows(self, rows: List[tuple]) -> bool:
        """同步落一批行——**唯一 SQL 出口**（队列 writer 与 sync 模式共用）。

        异常只记日志并返回 False：调用方（拒绝路径）绝不能因为诊断落库失败而改变语义。
        """
        if not rows:
            return True
        # A12：字符串 UUID 主键由写入方生成（一次批量内逐行唯一，跨实例不撞号）
        if self._uuid_id:
            rows = [(uuid.uuid4().hex,) + tuple(r) for r in rows]
        try:
            from src.kernel.db_registry import cursor_for

            with cursor_for(self._db_domain, write=True) as c:
                c.executemany(self._insert_sql, rows)
            return True
        except Exception as e:  # noqa: BLE001 - 落库失败只丢诊断行
            log.warning(f"{self.label} ingest failed ({len(rows)} rows): {e}")
            return False

    def enqueue(self, row: tuple) -> bool:
        """入队一行；返回是否入队成功（队满/关闭 → False，绝不抛）。"""
        try:
            self.q.put_nowait(row)
            self._enqueued += 1
            return True
        except queue.Full:
            self.dropped += 1
            return False
        except Exception as e:  # noqa: BLE001 - 诊断数据不能影响拒绝语义
            self.failed += 1
            log.debug(f"{self.label} enqueue failed: {e}")
            return False

    # ---------------------------------------------------------------- 后台线程

    def _run(self) -> None:
        batch: List[tuple] = []
        while not self._stop.is_set():
            try:
                rec = self.q.get(timeout=1.0)
            except queue.Empty:
                rec = None                      # 空闲轮询：本轮无新行，直接落已有的批
            if rec is not None:
                batch.append(rec)
            while len(batch) < self._batch_size:
                try:
                    batch.append(self.q.get_nowait())
                except queue.Empty:
                    break
            if batch:
                self._flush(batch)
                self._processed += len(batch)
                batch = []

    def _flush(self, batch: List[tuple]) -> bool:
        if self.write_rows(batch):
            self.written += len(batch)
            return True
        self.failed += len(batch)
        return False

    def flush(self, timeout: float = 2.0) -> None:
        """等待「已入队」的行全部落库（测试/优雅关闭用）；超时返回，不抛。"""
        target = self._enqueued
        deadline = time.time() + timeout
        while time.time() < deadline and self._processed < target:
            time.sleep(0.02)

    def stats(self) -> Dict[str, Any]:
        return {"queued": self.q.qsize(), "written": self.written,
                "dropped": self.dropped, "failed": self.failed}