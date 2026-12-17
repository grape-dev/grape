"""Issue #5291：ops 错误日志按消息指纹分组，单条洪泛不再挤掉其它告警。

现象：`/api/dashboard/ops/error-logs?limit=300` 从日志尾部倒序取数、凑满 300 即停。
一条 `runtime task access denied` 以 21–75 条/秒刷屏时，300 条全是它，同窗口的
`ENGINE_BACKEND_DEGRADED` 等告警在返回前就被挤出窗口，面板读到的「无告警」实为
「被挤掉」。

修复口径：解析器深读 `limit × 因子` 条，再按消息指纹（去时间戳/UUID/十六进制/数字）
分组——同组只留一条样例 + `count` + 组内最早/最晚时间戳。端到端验收：洪泛折叠成一行，
被它挡在 300 条窗口之外的真实告警仍可见。
"""
import json
import os
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

ALARM_MSGS = (
    "ENGINE_BACKEND_DEGRADED engine=opencode device=ecs-grape-wo-0003 score=0.42",
    "CROSS_ENGINE_EXECUTION mismatch engine=hermes task=t_0cd6ebb90144",
    "db_lock slow hold ms=812 table=grape_t_agent_events",
)
FLOOD_MSG = ("runtime task access denied: task=t_0cd6ebb90144 "
             "credential_id=1000709 reason=cross_runtime")


def _write_log_dir(tmp_path, flood_lines=400):
    """造一段「3 条真实告警 → 400 条同一消息洪泛」的日志，尾部倒序读时告警先在窗口外。"""
    logs = tmp_path / "logs"
    logs.mkdir()
    rows = []
    for i, msg in enumerate(ALARM_MSGS):
        rows.append({"ts": f"2026-12-02T02:0{i}:0{i}.000Z", "level": "ERROR",
                     "component": "devops-bot", "message": msg, "request_id": "-"})
    for i in range(flood_lines):
        rows.append({"ts": f"2026-12-02T02:01:{i % 60:02d}.{i:03d}Z", "level": "WARNING",
                     "component": "devops-bot", "message": FLOOD_MSG, "request_id": "-"})
    with open(logs / "devops-bot.log", "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return logs


@pytest.fixture
def ops_client(tmp_path, monkeypatch):
    from src.api.deps import require_org_member
    from src.api.main import app
    import src.kernel.config as _cfg

    monkeypatch.setattr(_cfg, "LOG_DIR", str(_write_log_dir(tmp_path)))
    user = {"id": 5291, "username": "ops-user", "org_id": 0, "org_role": "owner"}
    app.dependency_overrides[require_org_member] = lambda: user
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(require_org_member, None)


def test_flood_collapses_and_alarms_stay_visible(ops_client):
    """洪泛折叠成 1 行（带 count），被它挤出 300 条窗口的告警仍返回。"""
    r = ops_client.get("/api/dashboard/ops/error-logs", params={"limit": 300})
    assert r.status_code == 200, r.text
    body = r.json()
    entries = body["entries"]

    messages = [e.get("message", "") for e in entries]
    for alarm in ALARM_MSGS:
        assert alarm in messages, messages[:5]

    floods = [e for e in entries if e.get("message", "").startswith("runtime task access denied")]
    assert len(floods) == 1, floods
    assert floods[0]["count"] == 400
    assert floods[0]["first_ts"] and floods[0]["last_ts"]
    assert floods[0]["first_ts"] <= floods[0]["last_ts"]

    # 外框：raw_count 是折叠前条数，count 是返回行数
    assert body["raw_count"] == 403
    assert body["count"] == len(entries) == 4


def test_entries_keep_their_original_fields(ops_client):
    """分组只加字段：样例条目的原有字段与级别/来源不变，前端零改动可用。"""
    r = ops_client.get("/api/dashboard/ops/error-logs",
                       params={"limit": 300, "level": "ERROR"})
    assert r.status_code == 200, r.text
    entries = r.json()["entries"]

    # 面板按尾部倒序返回（最新在前），故告警顺序与写入顺序相反
    assert [e["message"] for e in entries] == list(reversed(ALARM_MSGS))
    for e in entries:
        assert e["level"] == "ERROR"
        assert e["component"] == "devops-bot"
        assert e["source"] == "主控"
        assert "count" not in e, "非同组重复的单条告警不该被加计数"


def test_group_cap_keeps_unique_alerts_visible(tmp_path, monkeypatch):
    """组数封顶后仍返回每条唯一告警：封顶限的是分组状态，不是告警条数。"""
    from src.api.deps import require_org_member
    from src.api.main import app
    import src.kernel.config as _cfg
    from src.domains.insight.routes import dashboard as dash

    # 消息必须逐条不同——指纹会把数字折叠成占位符，用字母后缀保唯一
    unique = ["unique alarm " + chr(97 + i % 26) + chr(97 + (i // 26) % 26)
              + chr(97 + (i // 676) % 26) for i in range(dash._ERRLOG_MAX_GROUPS + 50)]
    logs = tmp_path / "logs"
    logs.mkdir()
    with open(logs / "devops-bot.log", "w", encoding="utf-8") as f:
        for i, msg in enumerate(unique):
            f.write(json.dumps({"ts": f"2026-12-02T03:{i // 60:02d}:{i % 60:02d}.000Z",
                                "level": "ERROR", "component": "devops-bot",
                                "message": msg, "request_id": "-"}) + "\n")

    monkeypatch.setattr(_cfg, "LOG_DIR", str(logs))
    app.dependency_overrides[require_org_member] = lambda: {
        "id": 5291, "username": "ops-user", "org_id": 0, "org_role": "owner"}
    try:
        body = TestClient(app).get("/api/dashboard/ops/error-logs",
                                   params={"limit": len(unique)}).json()
    finally:
        app.dependency_overrides.pop(require_org_member, None)

    assert body["count"] == len(unique), (body["count"], len(unique))
    assert {e["message"] for e in body["entries"]} == set(unique)