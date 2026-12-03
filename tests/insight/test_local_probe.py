"""本机直连健康探测测试（local-direct-health-probe-design.md P01-P08 核心）。"""
import os
import sys
import time

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine.local_probe import probe_local_engines, LOCAL_PROBE_TIMEOUT


def test_probe_normal_cli_healthy():
    """P01：正常 CLI（python --version）→ healthy=True + version 非空"""
    eng = {"name": "testcli", "cli_path": sys.executable, "installed": True}
    out = probe_local_engines([eng])[0]
    assert out["healthy"] is True
    assert out["version"]


def test_probe_missing_cli_unhealthy():
    """P02：无 cli/未安装 → healthy=False，不抛错"""
    out = probe_local_engines([{"name": "x", "cli_path": "", "installed": False}])[0]
    assert out["healthy"] is False


def test_probe_nonzero_exit_unhealthy():
    """P08：CLI 返回非零 → healthy=False"""
    out = probe_local_engines([{"name": "x", "cli_path": sys.executable, "installed": True,
                                "probe_args": ["-c", "import sys; sys.exit(3)"]}])[0]
    assert out["healthy"] is False


def test_probe_hung_cli_timeout():
    """P03：CLI 挂起 → 5s 超时 → healthy=False"""
    eng = {"name": "hung", "cli_path": sys.executable, "installed": True,
           "probe_args": ["-c", "import time; time.sleep(60)"]}
    t0 = time.time()
    out = probe_local_engines([eng])[0]
    elapsed = time.time() - t0
    assert out["healthy"] is False
    assert elapsed < LOCAL_PROBE_TIMEOUT + 3


def test_probe_acp_shallow_uses_acp_timeout(tmp_path):
    """ACP 握手型浅探（首参 acp）用 ACP 口径超时，不再按 --version 的 5s 扣减。

    2026-12-03 8050 实例实测：hermes 冷启动 import 吃满 5s → probe timeout (5s)
    误报 healthy=0。守卫：挂起的 acp 伪 CLI 至少活到 5s 之后才被判超时
    （用 --version 口径必在 5s 处被杀，elapsed < 6）。
    """
    from src.domains.runtime.engine.acp_bootstrap import ACP_CHECK_TIMEOUT
    import subprocess as _sp
    fake = tmp_path / "acp-fake"
    fake.write_text("#!/usr/bin/env bash\nsleep 120\n")
    fake.chmod(0o755)
    eng = {"name": "acp-hung", "cli_path": str(fake), "installed": True,
           "probe_args": ["acp", "--check"]}
    t0 = time.time()
    out = probe_local_engines([eng])[0]
    elapsed = time.time() - t0
    assert out["healthy"] is False
    assert out["probe_error"] == f"probe timeout ({ACP_CHECK_TIMEOUT}s)"
    assert elapsed >= 5.5  # 不是 5s 口径杀的
    assert elapsed < ACP_CHECK_TIMEOUT + 10  # 也没超 ACP 口径太多（总闸兜底另计）


def test_probe_total_budget_follows_acp_scope(monkeypatch):
    """QA 复审 O1：总闸随 ACP 口径派生，不再拍死 35。

    守卫两条：①默认（未显式钳制）时总闸 = 2×ACP 浅探口径 + 最小模型调用 5s
    + 5s 余量（浅探上抬后总闸小于单引擎最坏耗时会撞闸误判 healthy=False，
    Issue #2545 教训）；②显式钳制值（测试/运维）优先，仍被尊重。
    """
    from src.domains.runtime.engine.local_probe import (
        _local_probe_total_budget, _local_probe_acp_timeout, MODEL_CALL_TIMEOUT)
    from src.domains.runtime.engine import local_probe as _lp
    # 默认派生口径
    assert _local_probe_total_budget() == round(
        _local_probe_acp_timeout() * 2 + MODEL_CALL_TIMEOUT + 5, 1)
    # ACP 口径默认 20s（acp_bootstrap.ACP_CHECK_TIMEOUT），即总闸 ≥ 45，
    # 不再是拍死的 35（2×20+5+5=45）
    assert _local_probe_total_budget() >= 45
    # 显式钳制优先（test_issue_4219 预算软失败用例依赖该覆盖形态）
    monkeypatch.setattr(_lp, "LOCAL_PROBE_MAX_TOTAL", 0.05)
    assert _local_probe_total_budget() == 0.05



def test_probe_multiple_completes():
    """P04：多引擎并发探测均完成"""
    engs = [
        {"name": f"c{i}", "cli_path": sys.executable, "installed": True} for i in range(4)
    ]
    out = probe_local_engines(engs)
    assert len(out) == 4
    assert all(o["healthy"] for o in out)


def test_probe_save_writes_healthy_to_db():
    """P05：探测结果经 save_agent_runtimes 写入 DB 后 healthy=1"""
    from src.domains.mgmt.user import db as user_db
    from src.kernel.session_manager import db, db_lock
    name = "probe-test-local"
    with db_lock:
        db.cursor().execute("DELETE FROM agent_runtimes WHERE name=?", (name,))
        db.commit()
    out = probe_local_engines([{"name": name, "cli_path": sys.executable, "installed": True,
                                "display_name": "ProbeTest"}])
    user_db.save_agent_runtimes(out)
    with db_lock:
        row = db.cursor().execute("SELECT healthy, version FROM agent_runtimes WHERE name=?", (name,)).fetchone()
    assert row and row[0] == 1 and row[1]
    with db_lock:
        db.cursor().execute("DELETE FROM agent_runtimes WHERE name=?", (name,))
        db.commit()
