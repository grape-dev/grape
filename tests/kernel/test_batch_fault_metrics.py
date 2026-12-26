import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from prometheus_client import CollectorRegistry

from src.kernel import batch_fault_metrics as bfm


def test_noop_before_install():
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


def test_fault_inc_accumulates_by_kind_and_detail():
    saved, bfm._FAULT = bfm._FAULT, None
    try:
        reg = CollectorRegistry()
        bfm.install(reg)
        bfm.fault_inc("wrapper_identity_mismatch", detail="cjk")
        bfm.fault_inc("wrapper_identity_mismatch", detail="cjk")
        bfm.fault_inc("skill_materialize_timeout", detail="wait_budget_expired")
        c1 = bfm._FAULT.labels(kind="wrapper_identity_mismatch", detail="cjk")
        c2 = bfm._FAULT.labels(kind="skill_materialize_timeout", detail="wait_budget_expired")
        b1, b2 = c1._value.get(), c2._value.get()
        bfm.fault_inc("wrapper_identity_mismatch", detail="cjk")
        bfm.fault_inc("wrapper_identity_mismatch", detail="cjk")
        bfm.fault_inc("skill_materialize_timeout", detail="wait_budget_expired")
        assert c1._value.get() - b1 == 2
        assert c2._value.get() - b2 == 1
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

