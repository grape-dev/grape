"""scan 计数回填（文档 §10.22.6）：Worker 快照 → added/disabled/updated → scan job/API。

mgmt 只做 DB reconcile（不触平台 API）；空扫描不得批量 disable（平台抖动防护）。
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.kernel import db_registry

PID = "scan-count-prov"
NOW = datetime.now(timezone.utc).isoformat()


def _tpl_row(tpl_id: str, template_id: str, *, desc: str = "", enabled: int = 1,
             review: str = "published", probe: str = "ok", missing: str = "") -> None:
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_templates WHERE id=?", (tpl_id,))
        c.execute("INSERT INTO grape_t_sandbox_templates "
                  "(id, name, provider_id, template_id, description, enabled, source, "
                  "review_status, visibility, probe_status, missing_since, created_at, updated_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (tpl_id, template_id, PID, template_id, desc, enabled, "admin",
                   review, "global", probe, missing, NOW, NOW))


@pytest.fixture(autouse=True)
def _cleanup():
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?", (PID,))
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs "
                  "WHERE provider_id=? AND job_type='scan'", (PID,))
    yield
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?", (PID,))
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs "
                  "WHERE provider_id=? AND job_type='scan'", (PID,))


def test_reconcile_returns_real_added_updated_disabled_counts():
    from src.domains.mgmt.public import reconcile_sandbox_scan_result

    _tpl_row("sc-keep", "tpl-keep", desc="v1")
    _tpl_row("sc-gone", "tpl-gone")
    live = [
        {"template_id": "tpl-keep", "name": "keep", "status": "ready", "description": "v1"},
        {"template_id": "tpl-new", "name": "new", "status": "ready", "description": ""},
        {"template_id": "tpl-bad", "name": "bad", "status": "failed"},
    ]
    out = reconcile_sandbox_scan_result(PID, live, actor="test")
    assert out["scanned"] == 3 and out["valid"] == 2
    assert out["added"] == 1, "新模板要真实计入 added（旧 worker 分支恒 0 的失真已修）"
    assert out["updated"] == 1, "已存在且命中的模板计入 updated"
    assert out["disabled"] == 1, "平台快照缺失的模板要计入 disabled"
    # A14：已发布契约还要求 added_templates / existing_templates 列表（旧实现恒空）
    assert [x.get("template_id") for x in out.get("added_templates") or []] == ["tpl-new"]
    assert [x.get("template_id") for x in out.get("existing_templates") or []] == ["tpl-keep"]
    assert out["added_templates"][0].get("alias") == "new"
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT template_id, review_status, enabled FROM grape_t_sandbox_templates "
                  "WHERE provider_id=? ORDER BY template_id", (PID,))
        rows = {r[0]: (r[1], int(r[2] or 0)) for r in c.fetchall()}
    assert rows["tpl-new"][0] == "draft" and rows["tpl-new"][1] == 0
    assert rows["tpl-gone"][0] == "disabled" and rows["tpl-gone"][1] == 0
    assert rows["tpl-keep"][0] == "published"


def test_empty_scan_never_disables_templates():
    from src.domains.mgmt.public import reconcile_sandbox_scan_result

    _tpl_row("sc-a", "tpl-a")
    out = reconcile_sandbox_scan_result(PID, [], actor="test")
    assert out["added"] == 0 and out["disabled"] == 0
    assert out.get("skipped") == "empty scan"
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT enabled FROM grape_t_sandbox_templates WHERE id='sc-a'")
        assert int(c.fetchone()[0] or 0) == 1, "空扫描不得把模板判死"


def test_revision_change_marks_disabled_and_requires_reprobe():
    from src.domains.mgmt.public import reconcile_sandbox_scan_result

    _tpl_row("sc-rev", "tpl-rev", desc="old")
    out = reconcile_sandbox_scan_result(
        PID, [{"template_id": "tpl-rev", "status": "ready", "description": "new"}])
    assert out["disabled"] == 1
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT probe_status, review_status, enabled FROM grape_t_sandbox_templates "
                  "WHERE id='sc-rev'")
        assert c.fetchone() == ("stale", "draft", 0)


def test_scan_job_api_returns_added_disabled_updated():
    from src.domains.mgmt.admin.global_workers_routes import admin_get_scan_job

    job_id = "sc-job-counts"
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("INSERT INTO grape_t_sandbox_worker_jobs "
                  "(id, provider_id, template_db_id, status, job_type, scan_total, scan_done, "
                  "scan_failed, scan_added, scan_disabled, scan_updated, error, created_by, "
                  "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (job_id, PID, "", "succeeded", "scan", 7, 5, 0, 2, 1, 4, "", "admin", NOW, NOW))
    out = admin_get_scan_job(PID, job_id, admin={"id": 1, "username": "admin"})
    assert (out["total"], out["done"], out["added"], out["disabled"], out["updated"]) == \
        (7, 5, 2, 1, 4)
    assert out["executor"] == "worker"