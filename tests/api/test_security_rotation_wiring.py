"""安全密钥轮换的接线锚测试：mgmt 两个入口的 lifespan + 示例配置默认值。"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _lifespan_source(relative: str) -> str:
    source = (ROOT / relative).read_text(encoding="utf-8")
    start = source.index("async def lifespan(")
    return source[start:]


def _assert_started_before_yield_and_stopped_after(relative: str) -> None:
    body = _lifespan_source(relative)
    assert "from src.kernel.security_rotation import start_rotation_scheduler" in body
    assert "from src.kernel.security_rotation import stop_rotation_scheduler" in body
    start = body.index("start_rotation_scheduler()")
    yield_at = body.index("\n    yield\n")
    stop = body.index("stop_rotation_scheduler()")
    assert start < yield_at < stop


def test_main_lifespan_starts_and_stops_rotation_scheduler():
    _assert_started_before_yield_and_stopped_after("src/api/main.py")


def test_grape_server_lifespan_starts_and_stops_rotation_scheduler():
    _assert_started_before_yield_and_stopped_after("src/api/grape_server.py")


def test_security_example_declares_disabled_rotation_policy():
    config = json.loads(
        (ROOT / "configs" / "security.example.json").read_text(encoding="utf-8"))
    rotation = config["key_rotation"]
    assert rotation["enabled"] is False
    assert rotation["mode"] == ""
    assert rotation["propagation_seconds"] == 5
    assert rotation["check_interval_minutes"] == 60
    domains = rotation["domains"]
    assert set(domains) == {"jwt", "admin_jwt", "llm_broker"}
    for name in ("jwt", "admin_jwt"):
        assert domains[name]["enabled"] is False
        assert domains[name]["interval_days"] == 30
        assert domains[name]["grace_days"] == 30
    llm = domains["llm_broker"]
    assert llm["enabled"] is False
    assert llm["interval_days"] == 30
    assert llm["grace_minutes"] == 70
