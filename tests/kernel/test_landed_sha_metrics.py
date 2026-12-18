"""Issue #7171 合入对账指标：install 幂等 + 状态/快照枚举计数 + 未知值归一。"""
from __future__ import annotations

from prometheus_client import CollectorRegistry

from src.kernel import landed_sha_metrics as lsm


def _detach(reg):
    lsm._INSTALLS[:] = [i for i in lsm._INSTALLS if i["registry"] is not reg]


def test_observe_is_noop_before_install():
    saved = list(lsm._INSTALLS)
    try:
        lsm._INSTALLS.clear()
        lsm.observe_landed_status("mismatch", "alarmed")
        lsm.observe_source_snapshot(True, False)
    finally:
        lsm._INSTALLS[:] = saved


def test_install_registers_and_counts_status_and_snapshot_metrics():
    reg = CollectorRegistry()
    assert lsm.install(reg) is True
    try:
        assert lsm.install(reg) is False
        lsm.observe_landed_status("mismatch", "alarmed")
        lsm.observe_landed_status("unverified", "unverified")
        lsm.observe_landed_status("bogus", "bogus")
        assert reg.get_sample_value(lsm.STATUS_TOTAL_METRIC,
                                    {"status": "mismatch", "decision": "alarmed"}) == 1.0
        assert reg.get_sample_value(lsm.STATUS_TOTAL_METRIC,
                                    {"status": "unverified", "decision": "unverified"}) == 1.0
        assert reg.get_sample_value(lsm.STATUS_TOTAL_METRIC,
                                    {"status": "unknown", "decision": "unknown"}) == 1.0
        lsm.observe_source_snapshot(False, False)
        lsm.observe_source_snapshot(True, False)
        lsm.observe_source_snapshot(False, True)
        for outcome in ("consistent", "mismatch", "unresolved"):
            assert reg.get_sample_value(lsm.SOURCE_SNAPSHOT_TOTAL_METRIC,
                                        {"outcome": outcome}) == 1.0
    finally:
        _detach(reg)
