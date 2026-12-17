# -*- coding: utf-8 -*-
"""三闸 Critical-2：新增故障面计数器（grape_batch_fault_total{kind,detail}）。

wrapper 身份不一致 / 物化等待超时 / XFF fail-closed 拒绝三类故障此前只落日志，
Grafana 无面板。本套件钉住：①计数语义（install 后按 kind/detail 精确累计）②no-op
安全性（未 install 时调用不抛）③kind 白名单（未知 kind 不计数）④observability
registry 挂载后三埋点计数真实落地。
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from prometheus_client import CollectorRegistry

from src.kernel import batch_fault_metrics as bfm


def test_noop_before_install():
    # 未 install：全部 no-op，不抛异常
    saved, bfm._FAULT = bfm._FAULT, None
    try:
        bfm.fault_inc("wrapper_identity_mismatch", detail="hermes")
        assert bfm._FAULT is None
    finally:
        bfm._FAULT = saved


def test_install_idempotent():
    saved, bfm._FAULT = bfm._FAULT, None
    try:
        reg = CollectorRegistry()
        bfm.install(reg)
        first = bfm._FAULT
        bfm.install(reg)
        assert bfm._FAULT is first
    finally:
        bfm._FAULT = saved


def test_unknown_kind_not_counted():
    saved, bfm._FAULT = bfm._FAULT, None
    try:
        reg = CollectorRegistry()
        bfm.install(reg)
        bfm.fault_inc("something_else", detail="x")
        total = 0
        for s in reg.collect():
            for m in s.samples:
                total += m.value
        assert total == 0
    finally:
        bfm._FAULT = saved

