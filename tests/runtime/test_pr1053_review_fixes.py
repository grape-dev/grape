import os
import re
import subprocess
import sys

from src.domains.mgmt.routes import autopilot as ap
from src.kernel.session_manager import db, db_lock

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
EXEC_ID = 1905300001
TASK_ID = 1053
ATID = "t_1053_probe"


def _cleanup():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM autopilot_executions WHERE id=?", (EXEC_ID,))
        db.commit()


def _seed():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM autopilot_executions WHERE id=?", (EXEC_ID,))
        c.execute(
            "INSERT INTO autopilot_executions "
            "(id, task_id, status, retry_count, result, error, started_at, completed_at, "
            " created_at, agent_type, findings_json, agent_task_id) "
            "VALUES (?, ?, 'success', 0, 'ok', '', '2026-11-09T10:00:00+00:00', "
            " '2026-11-09T10:01:00+00:00', '2026-11-09T10:00:00+00:00', 'vod', '', ?)",
            (EXEC_ID, TASK_ID, ATID),
        )
        db.commit()


def _find(result):
    for row in result["executions"]:
        if row["id"] == EXEC_ID:
            return row
    raise AssertionError("seeded execution not returned")


def _stub_visible_tasks(monkeypatch):
    monkeypatch.setattr(ap, "_visible_task_ids", lambda user: [TASK_ID], raising=False)


def test_executions_degrades_when_agent_task_id_column_missing(monkeypatch):
    _seed()
    try:
        real_cols = ["id", "task_id", "status", "retry_count", "result", "error",
                     "started_at", "completed_at", "created_at", "agent_type", "findings_json"]
        monkeypatch.setattr(ap, "_autopilot_exec_cols", lambda: list(real_cols))
        _stub_visible_tasks(monkeypatch)
        out = ap.list_executions(user={}, task_id=None, status=None, limit=50, offset=0)
        assert _find(out)["agent_task_id"] == ""
    finally:
        _cleanup()


def test_executions_reads_agent_task_id_when_column_present(monkeypatch):
    _seed()
    try:
        _stub_visible_tasks(monkeypatch)
        out = ap.list_executions(user={}, task_id=None, status=None, limit=50, offset=0)
        assert _find(out)["agent_task_id"] == ATID
    finally:
        _cleanup()


def test_server_url_placeholders_use_matching_bases(monkeypatch):
    from src import prompt_builder as pb

    monkeypatch.setattr(pb, "_resolve_server_url", lambda runtime_id=0: "http://rt.example:8080")
    monkeypatch.setattr(pb, "_resolve_business_server_url", lambda runtime_id=0: "http://biz.example")
    out = pb._apply_server_url_placeholders(
        "A {{SERVER_URL}}/api/issues B {{RUNTIME_SERVER_URL}}/api/a2a C")
    assert out == ("A http://biz.example/api/issues "
                   "B http://rt.example:8080/api/a2a C")
    assert "{{" not in out


def test_zombie_young_grace_env_override():
    code = ("from src.domains.runtime.engine.scheduler import ZOMBIE_YOUNG_GRACE_SECONDS as v;"
            "print(v)")
    for env_value, expected in (("77", "77"), (None, "120")):
        env = dict(os.environ)
        env.pop("ZOMBIE_YOUNG_GRACE_SECONDS", None)
        if env_value is not None:
            env["ZOMBIE_YOUNG_GRACE_SECONDS"] = env_value
        proc = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                              capture_output=True, text=True, timeout=120)
        assert proc.returncode == 0, proc.stderr[-800:]
        assert proc.stdout.strip().splitlines()[-1] == expected


def test_index_html_js_cache_versions_bumped():
    html = open(os.path.join(ROOT, "src/api/static/index.html"), encoding="utf-8").read()
    dash_m = re.search(r"pages/dashboard\.js\?v=(\d+)", html)
    app_m = re.search(r"js/app\.js\?v=(\d+)", html)
    assert dash_m and app_m, "index.html 缺少 JS 版本标记"
    assert int(dash_m.group(1)) >= 112, dash_m.group(0)
    assert int(app_m.group(1)) >= 214, app_m.group(0)