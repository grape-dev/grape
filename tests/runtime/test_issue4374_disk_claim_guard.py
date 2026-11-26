"""Issue #4374：claim 磁盘容量派发预检（阈值 / fail-open / 摘流 / 计数）。

钉死语义（spec 验收）：
- 可用字节低于阈值 → 拒绝（FIFO 跳过 / bound fail-closed），任务仍 queued；
- inode 低于阈值（总量已知且>0 时）→ 拒绝；
- 缺数据（旧 worker 未上报）→ fail-open，不计拒绝；
- 上报陈旧 → fail-open + 计数 reason=stale（滚动升级期间不得全站停派）；
- disk_pressure_state=cleanup_failed → 拒绝（清理失败摘流）；
- 阈值 env 可覆盖，等于阈值（边界）放行。
"""
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import pytest


@pytest.fixture()
def dguard_db(monkeypatch):
    from src.domains.runtime.engine import service as svc

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.executescript("""
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT, credential_id INTEGER DEFAULT 0
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY, name TEXT, status TEXT DEFAULT 'active',
        disk_avail_bytes BIGINT, disk_total_bytes BIGINT,
        disk_inode_avail BIGINT, disk_inode_total BIGINT,
        disk_reported_at VARCHAR(40), disk_pressure_state VARCHAR(32) DEFAULT ''
    );
    """)
    monkeypatch.setattr(svc, "db", conn)
    monkeypatch.setattr(svc, "db_lock", threading.RLock())
    yield conn
    conn.close()


def _node(conn, rid=9, cred=63, avail=10 * 1024 ** 3, total=40 * 1024 ** 3,
          inode_avail=100000, inode_total=1000000, reported="now",
          pressure="", name="worker-a"):
    if reported == "now":
        reported = datetime.now(timezone.utc).isoformat()
    elif reported == "old":
        reported = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    conn.execute("INSERT INTO agent_runtimes (id, name, credential_id) VALUES (?,?,?)",
                 (rid, name, cred))
    conn.execute(
        "INSERT INTO runtime_credentials (id, name, disk_avail_bytes, disk_total_bytes,"
        " disk_inode_avail, disk_inode_total, disk_reported_at, disk_pressure_state)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (cred, name, avail, total, inode_avail, inode_total, reported, pressure))
    conn.commit()


def test_healthy_node_passes(dguard_db):
    from src.domains.runtime.engine import service as svc
    _node(dguard_db)
    assert svc._disk_guard_blocks(dguard_db, "t1", 9) is False
    assert svc._disk_guard_decision(dguard_db, "t1", 9) is None


def test_low_avail_rejects_with_reason(dguard_db):
    from src.domains.runtime.engine import service as svc
    _node(dguard_db, avail=1024 ** 3)  # 1 GiB < 2 GiB
    decision = svc._disk_guard_decision(dguard_db, "t1", 9)
    assert decision == ("low_avail", "worker-a", True)
    assert svc._disk_guard_blocks(dguard_db, "t1", 9) is True


def test_avail_equal_to_threshold_passes(dguard_db, monkeypatch):
    from src.domains.runtime.engine import service as svc
    monkeypatch.setenv("RUNTIME_CLAIM_MIN_DISK_AVAIL_BYTES", str(2 * 1024 ** 3))
    _node(dguard_db, avail=2 * 1024 ** 3)
    assert svc._disk_guard_blocks(dguard_db, "t1", 9) is False


def test_low_inode_rejects(dguard_db):
    from src.domains.runtime.engine import service as svc
    _node(dguard_db, inode_avail=10, inode_total=1000000)
    assert svc._disk_guard_decision(dguard_db, "t1", 9) == ("low_inode", "worker-a", True)


def test_missing_data_fails_open(dguard_db):
    from src.domains.runtime.engine import service as svc
    _node(dguard_db, avail=None, total=None, inode_avail=None, inode_total=None)
    assert svc._disk_guard_blocks(dguard_db, "t1", 9) is False


def test_no_credential_row_fails_open(dguard_db):
    from src.domains.runtime.engine import service as svc
    assert svc._disk_guard_blocks(dguard_db, "t1", 999) is False


def test_stale_report_fails_open_but_is_counted(dguard_db):
    from src.domains.runtime.engine import service as svc
    _node(dguard_db, avail=10, reported="old")  # 容量很低但上报陈旧 1h
    assert svc._disk_guard_blocks(dguard_db, "t1", 9) is False
    assert svc._disk_guard_decision(dguard_db, "t1", 9) == ("stale", "worker-a", False)


def test_cleanup_failed_drains_node(dguard_db):
    from src.domains.runtime.engine import service as svc
    _node(dguard_db, pressure="cleanup_failed")
    assert svc._disk_guard_decision(dguard_db, "t1", 9) == (
        "cleanup_failed", "worker-a", True)
    assert svc._disk_guard_blocks(dguard_db, "t1", 9) is True


def test_skip_metric_registered_and_increments():
    pytest.importorskip("prometheus_client")
    from prometheus_client import CollectorRegistry, generate_latest
    from src.kernel import claim_disk_metrics as cdm

    reg = CollectorRegistry()
    assert cdm.install(reg) is True
    before = _counter_value(reg, "worker-metric", "low_avail")
    cdm.observe_skip("worker-metric", "low_avail")
    after = _counter_value(reg, "worker-metric", "low_avail")
    assert after == before + 1
    assert "grape_claim_skip_disk_total" in generate_latest(reg).decode()


def _counter_value(reg, host, reason):
    from prometheus_client import generate_latest
    for line in generate_latest(reg).decode().splitlines():
        if not line.startswith("grape_claim_skip_disk_total{"):
            continue
        if f'host="{host}"' in line and f'reason="{reason}"' in line:
            return float(line.rsplit(" ", 1)[-1])
    return 0.0