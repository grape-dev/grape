"""Admin 全局 Worker v1：新建 Provider / attach 多 Worker / Provider 修改。

并入 admin_global_worker_audit（publish/kill/redrive 审计留痕与失败脱敏）与
admin_global_worker_template_delete（全局模板删除 / missing 清理幂等）。"""
import hashlib

import pytest

# 合并导入（来自并入的同族测试文件）
import json

import uuid

from datetime import datetime, timezone

from fastapi import FastAPI

from fastapi.testclient import TestClient

from src.api.deps import require_admin

from src.domains.mgmt.admin import global_workers_routes as gw

from src.kernel import db_registry



def _admin():
    return {"id": 9, "username": "console-admin", "token_type": "admin"}


def _cleanup(provider_id: str = "", names=()):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        if provider_id:
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (provider_id,))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (provider_id,))
        for n in names:
            c.execute("SELECT id FROM runtime_credentials WHERE name=?", (n,))
            r = c.fetchone()
            if r:
                c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE credential_id=?", (r[0],))
                c.execute("DELETE FROM runtime_credentials WHERE id=?", (r[0],))
        db.commit()


def test_admin_global_worker_new_attach_and_update(monkeypatch):
    from src.domains.mgmt.admin.global_workers_routes import (
        GlobalWorkerBody, ProviderUpdateBody,
        admin_create_global_worker, admin_update_provider,
    )
    from src.kernel import worker_package
    from src.kernel import crypto
    monkeypatch.setattr(worker_package, "ensure_package_ready", lambda: None)
    # 单测不一定有 GRAPE_DB_ENCRYPTION_KEY；只验证落库链路，不验证密文格式。
    monkeypatch.setattr(crypto, "encrypt", lambda s: "enc:" + str(s or ""))
    monkeypatch.setattr(crypto, "decrypt", lambda s: str(s or "").removeprefix("enc:"))

    names = ("gw-test-new", "gw-test-attach")
    _cleanup(names=names)
    try:
        out1 = admin_create_global_worker(
            GlobalWorkerBody(name=names[0], platform="cubesandbox", provider_mode="new",
                             endpoint="https://cube.example.test", api_key="test-key",
                             max_sandboxes=5, template_governance="review"),
            request=None, admin=_admin())
        pid = str(out1["provider_id"])
        assert out1["token"].startswith("rta_")
        assert out1["command"].startswith("curl ")
        assert out1["cred_type"] == "sandbox"

        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("SELECT template_governance FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            assert c.fetchone()[0] == "review"
            c.execute("SELECT COUNT(*) FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
            assert c.fetchone()[0] == 1

        # attach 到同一 Provider：不新建 Provider，只新增 credential + member mapping
        out2 = admin_create_global_worker(
            GlobalWorkerBody(name=names[1], platform="cubesandbox", provider_mode="attach",
                             provider_id=pid, max_sandboxes=5, template_governance="review"),
            request=None, admin=_admin())
        assert out2["provider_id"] == pid
        assert out2["id"] != out1["id"]
        with db_lock:
            c = db.cursor()
            c.execute("SELECT COUNT(*) FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            assert c.fetchone()[0] == 1
            c.execute("SELECT COUNT(*) FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
            assert c.fetchone()[0] == 2

        # attach 的 mapping 已落库（runtime provider-configs 底层查询在单库测试
        # 拓扑下走不了 db_registry，因此这里验事实表）。
        with db_lock:
            c = db.cursor()
            c.execute("SELECT provider_id FROM grape_t_sandbox_provider_workers WHERE credential_id=?",
                      (int(out2["id"]),))
            assert c.fetchone()[0] == pid

        # 吊销一个 Worker：detach + 删 credential，Provider 保留
        from src.domains.mgmt.admin.global_workers_routes import admin_revoke_global_worker
        admin_revoke_global_worker(int(out2["id"]), admin=_admin())
        with db_lock:
            c = db.cursor()
            c.execute("SELECT COUNT(*) FROM runtime_credentials WHERE id=?", (int(out2["id"]),))
            assert c.fetchone()[0] == 0
            c.execute("SELECT COUNT(*) FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
            assert c.fetchone()[0] == 1
            c.execute("SELECT COUNT(*) FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            assert c.fetchone()[0] == 1

        # Provider 修改对共享 Provider 生效
        admin_update_provider(pid, ProviderUpdateBody(endpoint="https://cube2.example.test",
                                                      max_sandboxes=7,
                                                      template_governance="legacy"),
                              admin=_admin())
        with db_lock:
            c = db.cursor()
            c.execute("SELECT endpoint, max_sandboxes, template_governance "
                      "FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            r = c.fetchone()
            assert r[0] == "https://cube2.example.test"
            assert int(r[1]) == 7
            assert r[2] == "legacy"
    finally:
        _cleanup(names=names)


def test_admin_global_worker_reissue_disable_reset(monkeypatch):
    from src.domains.mgmt.admin.global_workers_routes import (
        GlobalWorkerBody, ReissueBody,
        admin_create_global_worker, admin_reissue_global_worker,
        admin_disable_global_worker, admin_reset_device_binding,
    )
    from src.kernel import worker_package, crypto
    monkeypatch.setattr(worker_package, "ensure_package_ready", lambda: None)
    monkeypatch.setattr(crypto, "encrypt", lambda s: "enc:" + str(s or ""))
    monkeypatch.setattr(crypto, "decrypt", lambda s: str(s or "").removeprefix("enc:"))
    name = "gw-test-lifecycle"
    _cleanup(names=(name,))
    try:
        out = admin_create_global_worker(
            GlobalWorkerBody(name=name, platform="cubesandbox", provider_mode="new",
                             endpoint="https://cube.example.test", api_key="test-key",
                             max_sandboxes=5, template_governance="review"),
            request=None, admin=_admin())
        cid = int(out["id"])
        old_hash = hashlib.sha256(str(out["token"]).encode()).hexdigest()
        new = admin_reissue_global_worker(cid, ReissueBody(reset_device_binding=True), admin=_admin())
        assert new["token"].startswith("rta_") and new["token"] != out["token"]
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("SELECT token_hash, status, device_name FROM runtime_credentials WHERE id=?", (cid,))
            row = c.fetchone()
            assert row[0] != old_hash
            assert row[1] == "active"
            assert (row[2] or "") == ""
        admin_disable_global_worker(cid, admin=_admin())
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status FROM runtime_credentials WHERE id=?", (cid,))
            assert c.fetchone()[0] == "disabled"
        admin_reset_device_binding(cid, admin=_admin())
        with db_lock:
            c = db.cursor()
            c.execute("SELECT device_name FROM runtime_credentials WHERE id=?", (cid,))
            assert (c.fetchone()[0] or "") == ""
    finally:
        _cleanup(names=(name,))


def test_admin_template_scan_publish_disable(monkeypatch):
    from src.domains.mgmt.admin.global_workers_routes import (
        GlobalWorkerBody, TemplatePublishBody,
        admin_create_global_worker, admin_scan_templates,
        admin_publish_template, admin_disable_template,
    )
    from src.kernel import worker_package, crypto
    monkeypatch.setattr(worker_package, "ensure_package_ready", lambda: None)
    monkeypatch.setattr(crypto, "encrypt", lambda s: "enc:" + str(s or ""))
    monkeypatch.setattr(crypto, "decrypt", lambda s: str(s or "").removeprefix("enc:"))
    name = "gw-test-template"
    _cleanup(names=(name,))
    try:
        out = admin_create_global_worker(
            GlobalWorkerBody(name=name, platform="cubesandbox", provider_mode="new",
                             endpoint="https://cube.example.test", api_key="test-key",
                             max_sandboxes=5, template_governance="review"),
            request=None, admin=_admin())
        pid = str(out["provider_id"])

        # Worker-pull only：扫描由 Worker 执行并回执模板快照，mgmt 只做 DB reconcile。
        monkeypatch.setattr(
            "src.domains.mgmt.admin.global_workers_support._require_worker_executor",
            lambda _pid, **_kw: {})
        monkeypatch.setattr(
            "src.domains.mgmt.public.run_sandbox_worker_job",
            lambda *_a, **_k: {"ok": True, "job_id": "scan-job-1", "result": {
                "scanned": 1, "valid": 1, "templates": [
                    {"template_id": "tpl-scan", "name": "scan", "status": "ready"}]}})
        scanned = admin_scan_templates(pid, admin=_admin())
        assert scanned["added"] == 1
        assert scanned["executor"] == "worker"
        assert scanned["worker_job_id"] == "scan-job-1"
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("SELECT id, review_status FROM grape_t_sandbox_templates "
                      "WHERE provider_id=? AND template_id='tpl-scan'", (pid,))
            tpl_id, review = c.fetchone()
            assert review == "draft"
        admin_publish_template(pid, tpl_id, TemplatePublishBody(engine_types=["hermes"], force=True),
                               admin=_admin())
        with db_lock:
            c = db.cursor()
            c.execute("SELECT review_status, enabled FROM grape_t_sandbox_templates WHERE id=?", (tpl_id,))
            assert c.fetchone() == ("published", 1)
            c.execute("SELECT COUNT(*) FROM grape_t_engine_template_binding "
                      "WHERE provider_id=? AND template_id=? AND engine_type='hermes'", (pid, tpl_id))
            assert c.fetchone()[0] == 1
        admin_disable_template(pid, tpl_id, admin=_admin())
        with db_lock:
            c = db.cursor()
            c.execute("SELECT review_status, enabled FROM grape_t_sandbox_templates WHERE id=?", (tpl_id,))
            assert c.fetchone() == ("disabled", 0)
    finally:
        _cleanup(names=(name,))


def test_admin_async_scan_job(monkeypatch):
    import time
    from src.domains.mgmt.admin.global_workers_routes import (
        GlobalWorkerBody, admin_create_global_worker,
        admin_create_scan_job, admin_get_scan_job,
    )
    from src.kernel import worker_package, crypto
    monkeypatch.setattr(worker_package, "ensure_package_ready", lambda: None)
    monkeypatch.setattr(crypto, "encrypt", lambda s: "enc:" + str(s or ""))
    monkeypatch.setattr(crypto, "decrypt", lambda s: str(s or "").removeprefix("enc:"))
    name = "gw-test-async-scan"
    _cleanup(names=(name,))
    pid = ""
    try:
        out = admin_create_global_worker(
            GlobalWorkerBody(name=name, platform="cubesandbox", provider_mode="new",
                             endpoint="https://cube.example.test", api_key="test-key",
                             max_sandboxes=5, template_governance="review"),
            request=None, admin=_admin())
        pid = str(out["provider_id"])
        # #7887：无在线 Worker 时不在入队前 409，而是正常落 queued job，
        # 返回 additive reason=NO_SCAN_EXECUTOR；mgmt 不 import adapter。
        res = admin_create_scan_job(pid, admin=_admin())
        assert res["status"] == "queued" and res["job_id"]
        assert res["reason"] == "NO_SCAN_EXECUTOR"
        # 同 Provider 已有 queued scan job 时复用，不重复落行。
        res2 = admin_create_scan_job(pid, admin=_admin())
        assert res2["reused"] is True and res2["job_id"] == res["job_id"]
        from src.kernel.session_manager import db as _db, db_lock as _db_lock
        with _db_lock:
            _c = _db.cursor()
            _c.execute("SELECT COUNT(*) FROM grape_t_sandbox_worker_jobs "
                       "WHERE provider_id=? AND job_type='scan'", (pid,))
            assert int(_c.fetchone()[0] or 0) == 1, "无 Worker 也要落 1 条 queued scan job"
    finally:
        _cleanup(provider_id=pid, names=(name,))


def test_worker_probe_report_writes_evidence(monkeypatch):
    """探针证据只来自 Worker 回报 + probe:<job_id> 台账（mgmt 无执行路径）。"""
    from src.domains.mgmt.admin.global_workers_routes import (
        GlobalWorkerBody, admin_create_global_worker, admin_create_probe_job,
    )
    from src.domains.mgmt.public import claim_sandbox_probe_job, report_sandbox_probe_job
    from src.kernel import worker_package, crypto
    monkeypatch.setattr(worker_package, "ensure_package_ready", lambda: None)
    monkeypatch.setattr(crypto, "encrypt", lambda s: "enc:" + str(s or ""))
    monkeypatch.setattr(crypto, "decrypt", lambda s: str(s or "").removeprefix("enc:"))
    name = "gw-test-probe"
    pid = ""
    _cleanup(names=(name,))
    try:
        out = admin_create_global_worker(
            GlobalWorkerBody(name=name, platform="cubesandbox", provider_mode="new",
                             endpoint="https://cube.example.test", api_key="test-key",
                             max_sandboxes=5, template_governance="review"),
            request=None, admin=_admin())
        pid = str(out["provider_id"])
        cid = int(out["id"])
        from src.kernel.session_manager import db, db_lock
        from src.kernel.sandbox_uid import new_row_uid
        tpl_id = new_row_uid()
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO grape_t_sandbox_templates "
                      "(id, name, provider_id, template_id, enabled, source, review_status, "
                      "visibility, probe_status, source_status, created_at, updated_at) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                      (tpl_id, "probe", pid, "tpl-probe", 0, "admin", "draft", "global",
                       "pending", "ready", "now", "now"))
            c.execute("UPDATE runtime_credentials SET cred_type='sandbox', platform=?, "
                      "status='active' WHERE id=?", ("cubesandbox", cid))
            c.execute("UPDATE grape_t_sandbox_provider_workers SET credential_id=? "
                      "WHERE provider_id=?", (cid, pid))
            db.commit()
        # 入队（executor 闸用真实绑定 + 新鲜心跳，这里直接放行预检）
        monkeypatch.setattr(
            "src.domains.mgmt.admin.executor_precheck.probe_executor_gate",
            lambda _pid: {"executor_count": 1, "executor_state": "available",
                          "executor_platform": "cubesandbox"})
        monkeypatch.setattr(
            "src.domains.runtime.public.sandbox_provider_capacity_snapshot",
            lambda _ids: [])
        job = admin_create_probe_job(pid, tpl_id, body=None, admin=_admin(),
                                     response=None)
        assert job["status"] == "queued"
        jobs = claim_sandbox_probe_job([pid], worker_name="worker:test",
                                       credential_id=cid, worker_version="h-1")
        assert jobs and jobs[0]["job_id"] == job["job_id"]
        # 缺台账 → failed（不是 succeeded）；有台账 → succeeded + 模板证据。
        import src.domains.contracts.sandbox_origin as origin_mod
        monkeypatch.setattr(origin_mod, "get_sandbox_origin_port",
                            lambda: type("P", (), {"bind_probe_sandbox": lambda *a, **k: 0})())
        out_failed = report_sandbox_probe_job(
            job["job_id"], worker_name="worker:test", credential_id=cid,
            status="succeeded", engines=["hermes"])
        assert out_failed["status"] == "failed"
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status FROM grape_t_sandbox_worker_jobs WHERE id=?",
                      (job["job_id"],))
            assert c.fetchone()[0] == "failed"
        # 重投后第二次带台账成功
        from src.domains.mgmt.public import redrive_sandbox_worker_job
        assert redrive_sandbox_worker_job(job["job_id"], operator="t")["redriven"] is True
        jobs2 = claim_sandbox_probe_job([pid], worker_name="worker:test",
                                        credential_id=cid, worker_version="h-1")
        assert jobs2 and jobs2[0]["job_id"] == job["job_id"]
        monkeypatch.setattr(origin_mod, "get_sandbox_origin_port",
                            lambda: type("P", (), {"bind_probe_sandbox": lambda *a, **k: 1})())
        res = report_sandbox_probe_job(
            job["job_id"], worker_name="worker:test", credential_id=cid,
            status="succeeded", engines=["hermes"])
        assert res["status"] == "succeeded" and res["probe_status"] == "ok"
        with db_lock:
            c = db.cursor()
            c.execute("SELECT probe_status, engines FROM grape_t_sandbox_templates WHERE id=?",
                      (tpl_id,))
            row = c.fetchone()
            assert row[0] == "ok" and "hermes" in (row[1] or "")
    finally:
        _cleanup(provider_id=pid, names=(name,))

def test_review_provider_rejects_second_device(monkeypatch):
    from src.domains.mgmt.admin.global_workers_routes import GlobalWorkerBody, admin_create_global_worker
    from src.domains.runtime.routes.runtime import RuntimeRegBody, runtime_register
    from src.kernel import worker_package, crypto
    from fastapi import HTTPException
    monkeypatch.setattr(worker_package, "ensure_package_ready", lambda: None)
    monkeypatch.setattr(crypto, "encrypt", lambda s: "enc:" + str(s or ""))
    monkeypatch.setattr(crypto, "decrypt", lambda s: str(s or "").removeprefix("enc:"))
    name = "gw-test-device"
    pid = ""
    _cleanup(names=(name,))
    try:
        out = admin_create_global_worker(
            GlobalWorkerBody(name=name, platform="cubesandbox", provider_mode="new",
                             endpoint="https://cube.example.test", api_key="test-key",
                             max_sandboxes=5, template_governance="review"),
            request=None, admin=_admin())
        pid = str(out["provider_id"])
        class _Req:
            headers = {}
            class client:
                host = "127.0.0.1"
        cid = int(out["id"])
        runtime_register(RuntimeRegBody(device_name="ecs-a", runtimes=[]), _Req(), credential_id=cid)
        with pytest.raises(HTTPException) as ei:
            runtime_register(RuntimeRegBody(device_name="ecs-b", runtimes=[]), _Req(), credential_id=cid)
        assert ei.value.status_code == 409
        assert ei.value.detail.get("error_code") == "DEVICE_MISMATCH"
    finally:
        _cleanup(provider_id=pid, names=(name,))


def test_admin_global_worker_attach_requires_existing_provider():
    from src.domains.mgmt.admin.global_workers_routes import GlobalWorkerBody, admin_create_global_worker
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        admin_create_global_worker(
            GlobalWorkerBody(name="gw-test-missing", platform="cubesandbox",
                             provider_mode="attach", provider_id="does-not-exist"),
            request=None, admin=_admin())
    assert ei.value.status_code == 404

def test_admin_publish_rejects_empty_engines_and_reactivates_binding(monkeypatch):
    from fastapi import HTTPException
    from src.domains.mgmt.admin.global_workers_routes import (
        GlobalWorkerBody, TemplatePublishBody,
        admin_create_global_worker, admin_publish_template, admin_disable_template,
    )
    from src.kernel import worker_package, crypto
    monkeypatch.setattr(worker_package, "ensure_package_ready", lambda: None)
    monkeypatch.setattr(crypto, "encrypt", lambda s: "enc:" + str(s or ""))
    monkeypatch.setattr(crypto, "decrypt", lambda s: str(s or "").removeprefix("enc:"))
    name = "gw-test-publish-engines"
    _cleanup(names=(name,))
    try:
        out = admin_create_global_worker(
            GlobalWorkerBody(name=name, platform="cubesandbox", provider_mode="new",
                             endpoint="https://cube.example.test", api_key="test-key",
                             max_sandboxes=5, template_governance="review"),
            request=None, admin=_admin())
        pid = str(out["provider_id"])
        from src.kernel.sandbox_uid import new_row_uid
        from src.kernel.session_manager import db, db_lock
        tpl_id = new_row_uid()
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO grape_t_sandbox_templates "
                      "(id, provider_id, template_id, name, alias, engines, enabled, source, "
                      "review_status, visibility, last_check_status, probe_status, probe_error, last_probe_at, "
                      "created_at, updated_at) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (tpl_id, pid, "tpl-empty", "empty", "", "[]", 0, "scan", "draft", "private",
                       "", "ok", "", "", "now", "now"))
            db.commit()
        with pytest.raises(HTTPException) as exc:
            admin_publish_template(pid, tpl_id, TemplatePublishBody(engine_types=[], force=False),
                                   admin=_admin())
        assert exc.value.status_code == 400
        assert exc.value.detail["error_code"] == "NO_ENGINES"

        with db_lock:
            c = db.cursor()
            c.execute("UPDATE grape_t_sandbox_templates SET engines='[\"hermes\"]' WHERE id=?", (tpl_id,))
            db.commit()
        admin_publish_template(pid, tpl_id, TemplatePublishBody(engine_types=[], force=False),
                               admin=_admin())
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status FROM grape_t_engine_template_binding "
                      "WHERE provider_id=? AND template_id=? AND engine_type='hermes'", (pid, tpl_id))
            assert c.fetchone()[0] == "active"
        admin_disable_template(pid, tpl_id, admin=_admin())
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status FROM grape_t_engine_template_binding "
                      "WHERE provider_id=? AND template_id=? AND engine_type='hermes'", (pid, tpl_id))
            assert c.fetchone()[0] == "disabled"
        admin_publish_template(pid, tpl_id, TemplatePublishBody(engine_types=[], force=False),
                               admin=_admin())
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status FROM grape_t_engine_template_binding "
                      "WHERE provider_id=? AND template_id=? AND engine_type='hermes'", (pid, tpl_id))
            assert c.fetchone()[0] == "active"
    finally:
        _cleanup(names=(name,))


def test_admin_reissue_disabled_requires_enable(monkeypatch):
    from fastapi import HTTPException
    from src.domains.mgmt.admin.global_workers_routes import (
        GlobalWorkerBody, ReissueBody,
        admin_create_global_worker, admin_reissue_global_worker,
        admin_disable_global_worker, admin_enable_global_worker,
    )
    from src.kernel import worker_package, crypto
    monkeypatch.setattr(worker_package, "ensure_package_ready", lambda: None)
    monkeypatch.setattr(crypto, "encrypt", lambda s: "enc:" + str(s or ""))
    monkeypatch.setattr(crypto, "decrypt", lambda s: str(s or "").removeprefix("enc:"))
    name = "gw-test-reissue-disabled"
    _cleanup(names=(name,))
    try:
        out = admin_create_global_worker(
            GlobalWorkerBody(name=name, platform="cubesandbox", provider_mode="new",
                             endpoint="https://cube.example.test", api_key="test-key",
                             max_sandboxes=5, template_governance="review"),
            request=None, admin=_admin())
        cid = int(out["id"])
        admin_disable_global_worker(cid, admin=_admin())
        with pytest.raises(HTTPException) as exc:
            admin_reissue_global_worker(cid, ReissueBody(reset_device_binding=False), admin=_admin())
        assert exc.value.status_code == 409
        assert exc.value.detail["error_code"] == "CREDENTIAL_DISABLED"
        admin_enable_global_worker(cid, admin=_admin())
        new = admin_reissue_global_worker(cid, ReissueBody(reset_device_binding=False), admin=_admin())
        assert new["token"].startswith("rta_")
    finally:
        _cleanup(names=(name,))


def test_admin_provider_only_has_no_worker(monkeypatch):
    from src.domains.mgmt.admin.global_workers_routes import ProviderCreateBody, admin_create_provider
    from src.kernel import crypto
    monkeypatch.setattr(crypto, "encrypt", lambda s: "enc:" + str(s or ""))
    name = "gw-test-provider-only"
    pid = ""
    try:
        out = admin_create_provider(
            ProviderCreateBody(name=name, platform="cubesandbox",
                               endpoint="https://cube.example.test", api_key="test-key",
                               max_sandboxes=5),
            admin=_admin())
        pid = str(out["provider_id"])
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("SELECT name, runtime_credential_id FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            row = c.fetchone()
            assert row[0] == name
            assert int(row[1] or 0) == 0
            c.execute("SELECT COUNT(*) FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
            assert c.fetchone()[0] == 0
    finally:
        _cleanup(provider_id=pid)


def test_admin_edit_provider_and_worker_names(monkeypatch):
    from src.domains.mgmt.admin.global_workers_routes import (
        GlobalWorkerBody, ProviderCreateBody, ProviderUpdateBody, WorkerUpdateBody,
        admin_create_provider, admin_update_provider,
        admin_create_global_worker, admin_update_global_worker,
    )
    from src.kernel import crypto
    monkeypatch.setattr(crypto, "encrypt", lambda s: "enc:" + str(s or ""))
    name = "gw-test-edit-names"
    pid = ""
    try:
        p = admin_create_provider(
            ProviderCreateBody(name=name, platform="cubesandbox",
                               endpoint="https://cube.example.test", api_key="k", max_sandboxes=5),
            admin=_admin())
        pid = p["provider_id"]
        admin_update_provider(pid, ProviderUpdateBody(name=name + "-p"), admin=_admin())
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("SELECT name FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            assert c.fetchone()[0] == name + "-p"

        w = admin_create_global_worker(
            GlobalWorkerBody(name=name + "-w", platform="cubesandbox", provider_mode="attach",
                             provider_id=pid, max_sandboxes=5),
            request=None, admin=_admin())
        cid = int(w["id"])
        admin_update_global_worker(cid, WorkerUpdateBody(name=name + "-w2"), admin=_admin())
        with db_lock:
            c = db.cursor()
            c.execute("SELECT name FROM runtime_credentials WHERE id=?", (cid,))
            assert c.fetchone()[0] == name + "-w2"
    finally:
        _cleanup(provider_id=pid, names=(name, name + "-w", name + "-w2"))


# ── P0（2026-12-23 复审）：reissue / disable / enable 必须以落库结果为准 ─────
def _worker_for_p0(monkeypatch, name: str):
    """建一个真实 global Worker，返回 (credential_id, provider_id)。"""
    from src.domains.mgmt.admin.global_workers_routes import (
        GlobalWorkerBody,
        admin_create_global_worker,
    )
    from src.kernel import crypto, worker_package
    monkeypatch.setattr(worker_package, "ensure_package_ready", lambda: None)
    monkeypatch.setattr(crypto, "encrypt", lambda s: "enc:" + str(s or ""))
    monkeypatch.setattr(crypto, "decrypt", lambda s: str(s or "").removeprefix("enc:"))
    _cleanup(names=(name,))
    out = admin_create_global_worker(
        GlobalWorkerBody(name=name, platform="cubesandbox", provider_mode="new",
                         endpoint="https://cube.example.test", api_key="test-key",
                         max_sandboxes=5, template_governance="review"),
        request=None, admin=_admin())
    return int(out["id"]), str(out["provider_id"])


def _collect_audit(monkeypatch) -> list:
    events: list = []
    monkeypatch.setattr("src.domains.mgmt.auth.audit.log_audit",
                        lambda event, **kw: events.append((event, kw.get("detail") or {})))
    return events


def _cred_row(cid: int) -> tuple:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT token_hash, status FROM runtime_credentials WHERE id=?", (cid,))
        row = c.fetchone()
    return tuple(row) if row else (None, None)


def test_reissue_write_miss_409_and_token_never_persisted(monkeypatch):
    """reissue 落库 0 行 → 409 CREDENTIAL_STATE_CHANGED，不返回新 token。"""
    from fastapi import HTTPException

    from src.domains.mgmt.admin.global_workers_routes import (
        ReissueBody,
        admin_reissue_global_worker,
    )
    name = "gw-test-p0-reissue-miss"
    cid, _pid = _worker_for_p0(monkeypatch, name)
    try:
        old_hash, _status = _cred_row(cid)
        events = _collect_audit(monkeypatch)
        monkeypatch.setattr(
            "src.domains.contracts.runtime_credentials_contract.admin_reissue_runtime_credential",
            lambda *a, **k: 0)
        with pytest.raises(HTTPException) as ei:
            admin_reissue_global_worker(cid, ReissueBody(reset_device_binding=False), admin=_admin())
        assert ei.value.status_code == 409
        assert ei.value.detail["error_code"] == "CREDENTIAL_STATE_CHANGED"
        assert "token" not in ei.value.detail
        # 未落库的 token 绝不改库：旧 token 仍然有效，问题在响应而不是数据。
        assert _cred_row(cid)[0] == old_hash
        assert any(d.get("action") == "reissue_failed" and d.get("outcome") == "failed"
                   for _e, d in events), "写未生效必须独立失败审计"
    finally:
        _cleanup(names=(name,))


def test_reissue_concurrent_delete_409_real_rowcount(monkeypatch):
    """读模型仍 active、真实行已被并发删除 → 真实 UPDATE 返回 0 行 → 409。

    不 mock 写原语：走真实 ``admin_reissue_runtime_credential`` 的 rowcount 判定。
    """
    from fastapi import HTTPException

    from src.domains.contracts import runtime_credentials_contract as rc
    from src.domains.mgmt.admin.global_workers_routes import (
        ReissueBody,
        admin_reissue_global_worker,
    )
    name = "gw-test-p0-reissue-race"
    cid, _pid = _worker_for_p0(monkeypatch, name)
    try:
        monkeypatch.setattr(rc, "admin_runtime_credential_row",
                            lambda _cid: {"id": int(_cid), "name": name, "scope": "global",
                                          "status": "active", "device_name": ""})
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
            db.commit()
        with pytest.raises(HTTPException) as ei:
            admin_reissue_global_worker(cid, ReissueBody(reset_device_binding=False), admin=_admin())
        assert ei.value.status_code == 409
        assert ei.value.detail["error_code"] == "CREDENTIAL_STATE_CHANGED"
    finally:
        _cleanup(names=(name,))


def test_reissue_disabled_never_generates_token(monkeypatch):
    """token 生成必须在权限/状态校验之后：停用凭据不得走到生成分支。"""
    import secrets

    from fastapi import HTTPException

    from src.domains.mgmt.admin.global_workers_routes import (
        ReissueBody,
        admin_disable_global_worker,
        admin_reissue_global_worker,
    )
    name = "gw-test-p0-reissue-order"
    cid, _pid = _worker_for_p0(monkeypatch, name)
    try:
        admin_disable_global_worker(cid, admin=_admin())

        def _boom(*_a, **_k):
            raise AssertionError("token 在通过权限/状态校验之前就生成了")

        monkeypatch.setattr(secrets, "token_urlsafe", _boom)
        with pytest.raises(HTTPException) as ei:
            admin_reissue_global_worker(cid, ReissueBody(), admin=_admin())
        assert ei.value.status_code == 409
        assert ei.value.detail["error_code"] == "CREDENTIAL_DISABLED"
    finally:
        _cleanup(names=(name,))


def test_disable_write_miss_409_and_status_unchanged(monkeypatch):
    from fastapi import HTTPException

    from src.domains.mgmt.admin.global_workers_routes import admin_disable_global_worker
    name = "gw-test-p0-disable-miss"
    cid, _pid = _worker_for_p0(monkeypatch, name)
    try:
        events = _collect_audit(monkeypatch)
        monkeypatch.setattr(
            "src.domains.contracts.runtime_credentials_contract.admin_set_runtime_credential_status",
            lambda *a, **k: 0)
        with pytest.raises(HTTPException) as ei:
            admin_disable_global_worker(cid, admin=_admin())
        assert ei.value.status_code == 409
        assert ei.value.detail["error_code"] == "CREDENTIAL_STATE_CHANGED"
        assert _cred_row(cid)[1] == "active", "写没命中时库里状态不得变化"
        assert any(d.get("action") == "disable_failed" and d.get("outcome") == "failed"
                   for _e, d in events)
    finally:
        _cleanup(names=(name,))


def test_disable_concurrent_delete_409_real_rowcount(monkeypatch):
    from fastapi import HTTPException

    from src.domains.contracts import runtime_credentials_contract as rc
    from src.domains.mgmt.admin.global_workers_routes import admin_disable_global_worker
    name = "gw-test-p0-disable-race"
    cid, _pid = _worker_for_p0(monkeypatch, name)
    try:
        monkeypatch.setattr(rc, "admin_runtime_credential_row",
                            lambda _cid: {"id": int(_cid), "name": name, "scope": "global",
                                          "status": "active", "device_name": ""})
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
            db.commit()
        with pytest.raises(HTTPException) as ei:
            admin_disable_global_worker(cid, admin=_admin())
        assert ei.value.status_code == 409
        assert ei.value.detail["error_code"] == "CREDENTIAL_STATE_CHANGED"
    finally:
        _cleanup(names=(name,))


def test_disable_response_is_readback_not_constant(monkeypatch):
    """写命中但行随即消失 → 回读拿不到 disabled，不得回常量成功。"""
    from fastapi import HTTPException

    from src.domains.contracts import runtime_credentials_contract as rc
    from src.domains.mgmt.admin.global_workers_routes import admin_disable_global_worker
    name = "gw-test-p0-disable-readback"
    cid, _pid = _worker_for_p0(monkeypatch, name)
    try:
        real_set = rc.admin_set_runtime_credential_status

        def _set_then_vanish(_cid, _status):
            rows = real_set(_cid, _status)
            from src.kernel.session_manager import db, db_lock
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM runtime_credentials WHERE id=?", (int(_cid),))
                db.commit()
            return rows

        monkeypatch.setattr(rc, "admin_set_runtime_credential_status", _set_then_vanish)
        with pytest.raises(HTTPException) as ei:
            admin_disable_global_worker(cid, admin=_admin())
        assert ei.value.status_code == 409
        assert ei.value.detail["error_code"] == "CREDENTIAL_STATE_CHANGED"
    finally:
        _cleanup(names=(name,))


def test_enable_write_miss_409_then_success_reads_back(monkeypatch):
    from fastapi import HTTPException

    from src.domains.contracts import runtime_credentials_contract as rc
    from src.domains.mgmt.admin.global_workers_routes import (
        admin_disable_global_worker,
        admin_enable_global_worker,
    )
    name = "gw-test-p0-enable-miss"
    cid, _pid = _worker_for_p0(monkeypatch, name)
    try:
        admin_disable_global_worker(cid, admin=_admin())
        events = _collect_audit(monkeypatch)
        with monkeypatch.context() as mp:
            mp.setattr(rc, "admin_set_runtime_credential_status", lambda *a, **k: 0)
            with pytest.raises(HTTPException) as ei:
                admin_enable_global_worker(cid, admin=_admin())
            assert ei.value.status_code == 409
            assert ei.value.detail["error_code"] == "CREDENTIAL_STATE_CHANGED"
        assert _cred_row(cid)[1] == "disabled"
        assert any(d.get("action") == "enable_failed" and d.get("outcome") == "failed"
                   for _e, d in events)
        # 写命中 → 响应回读真实状态（active），不是写死的常量
        res = admin_enable_global_worker(cid, admin=_admin())
        assert res["status"] == "active"
        assert _cred_row(cid)[1] == "active"
    finally:
        _cleanup(names=(name,))


# ----------------------------------------------------------------------------
# 合并自 tests/mgmt/test_admin_global_worker_audit.py（同族用例；函数体未改动）。
# ----------------------------------------------------------------------------

ADMIN = {"id": 9, "username": "console-admin", "token_type": "admin"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _audit(action: str) -> dict:
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        # #7887：真实动作落 event_type，不再统一 admin_config_saved；
        # 这里按 detail.action 查最近 admin 写操作（兼容新旧行）。
        c.execute("SELECT detail FROM audit_logs WHERE event_type LIKE 'admin_%' "
                  "ORDER BY seq DESC LIMIT 400")
        rows = c.fetchall() or []
    for row in rows:
        try:
            detail = json.loads(row[0] or "{}")
        except Exception:
            continue
        if str(detail.get("action") or "") == action:
            return detail
    raise AssertionError(f"缺少审计 action={action!r}")


def _mk_provider(platform="cubesandbox", runtime_credential_id=0) -> str:
    from src.kernel.session_manager import db, db_lock

    pid = "audit-prv-" + uuid.uuid4().hex[:10]
    now = _now()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_config "
            "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
            "max_sandboxes, runtime_credential_id, provider_uid, template_governance, "
            "created_at, updated_at, updated_by, validation_status, validation_error, "
            "validated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, "audit-provider", platform, f"https://{platform}.test", "enc:key",
             "{}", 1, 10, int(runtime_credential_id or 0), str(uuid.uuid4()), "review",
             now, now, "tester", "", "", ""))
        db.commit()
    return pid


def _mk_template(pid: str) -> str:
    from src.kernel.session_manager import db, db_lock

    tid = "audit-tpl-" + uuid.uuid4().hex[:10]
    now = _now()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_sandbox_templates "
            "(id, provider_id, name, template_id, engines, probe_status, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (tid, pid, "audit-tpl", "tmpl-audit",
             json.dumps([{"engine": "codex"}]), "ok", now, now))
        db.commit()
    return tid


def _mk_job(pid: str, status: str = "dead_letter") -> str:
    from src.kernel.session_manager import db, db_lock

    jid = "audit-job-" + uuid.uuid4().hex[:10]
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_sandbox_worker_jobs "
            "(id, provider_id, template_db_id, status, created_by, created_at, "
            "updated_at, job_type, attempt, error) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (jid, pid, "", status, "admin", _now(), _now(), "probe", 5, "boom"))
        db.commit()
    return jid


def _cleanup_audit(provider_ids=(), job_ids=()):
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        for pid in provider_ids:
            c.execute("DELETE FROM grape_t_engine_template_binding WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        for jid in job_ids:
            c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE id=?", (jid,))
        db.commit()


def _patch_kill_happy(monkeypatch, pid: str, *, ok=True, error="", result=None):
    """把杀箱的外部依赖（执行器快照 / 台账 / worker job / 收敛）全部打桩。"""
    from src.domains.contracts import sandbox_provider_contract as spc
    from src.domains.mgmt import public as mgmt_public
    from src.domains.mgmt.admin import executor_precheck as ep

    monkeypatch.setattr(ep, "provider_executor_snapshots",
                        lambda _ids: {pid: {"executor_state": "available",
                                            "executor_count": 1}})
    monkeypatch.setattr(spc, "cloud_sandbox_kill_target",
                        lambda _sid: {"provider_id": pid, "found": True})
    monkeypatch.setattr(
        mgmt_public, "run_sandbox_worker_job",
        lambda *_a, **_k: {"ok": ok, "job_id": "kill-job-audit",
                           "error": error,
                           "result": result if result is not None
                           else {"status": "killed"}})
    monkeypatch.setattr(spc, "converge_admin_sandbox_kill",
                        lambda *_a, **_k: {"sandbox_state": "killed",
                                           "task_state": "failed", "already": False})


def test_publish_template_writes_audit_actor_object_result():
    from src.domains.mgmt.admin.global_workers_templates import (
        TemplatePublishBody,
        admin_publish_template,
    )

    pid = _mk_provider()
    tid = _mk_template(pid)
    try:
        out = admin_publish_template(
            pid, tid, TemplatePublishBody(engine_types=["codex"]), admin=ADMIN)
        assert out["review_status"] == "published" and "codex" in out["engines"]
        detail = _audit("admin_template_published")
        assert detail["provider_id"] == pid
        assert detail["object_id"] == tid
        assert detail["template_id"] == tid
        assert detail["actor"] == "console-admin"
        assert detail["operator"] == "console-admin"
        assert detail["outcome"] == "ok"
        assert detail["result"]["review_status"] == "published"
        assert "codex" in detail["result"]["engines"]
    finally:
        _cleanup_audit(provider_ids=(pid,))


def test_publish_failure_audits_failed_action_and_redacts(monkeypatch):
    from src.domains.mgmt.admin import global_workers_templates as tpl

    pid = _mk_provider()
    tid = _mk_template(pid)
    monkeypatch.setattr(
        tpl, "_insert_ignore_verb",
        lambda: (_ for _ in ()).throw(
            RuntimeError("upstream 500: api_key=sk-live-SECRET123 "
                         "token=bearer-TOPSECRET retry later")))
    try:
        with pytest.raises(RuntimeError):
            tpl.admin_publish_template(
                pid, tid, tpl.TemplatePublishBody(engine_types=["codex"]), admin=ADMIN)
        detail = _audit("admin_template_publish_failed")
        assert detail["outcome"] == "failed"
        assert detail["provider_id"] == pid
        assert detail["object_id"] == tid
        assert "api_key=***" in detail["error"]
        assert "sk-live-SECRET123" not in detail["error"]
        assert "bearer-TOPSECRET" not in detail["error"]
    finally:
        _cleanup_audit(provider_ids=(pid,))


def test_sandbox_kill_enqueued_writes_audit_actor_object_result(monkeypatch):
    from src.domains.mgmt.admin import sandbox_providers as sp

    pid = _mk_provider()
    sid = "audit-sbx-" + uuid.uuid4().hex[:10]
    _patch_kill_happy(monkeypatch, pid)
    try:
        out = sp.admin_global_sandbox_kill(pid, sid, admin=ADMIN)
        assert out["status"] == "killed"
        detail = _audit("admin_sandbox_kill_enqueued")
        assert detail["provider_id"] == pid
        assert detail["sandbox_id"] == sid
        assert detail["job_id"] == "kill-job-audit"
        assert detail["status"] == "killed"
        assert detail["actor"] == "console-admin"
        assert detail["operator"] == "console-admin"
        assert detail["outcome"] == "ok"
    finally:
        _cleanup_audit(provider_ids=(pid,))


def test_sandbox_kill_failure_audits_failed_action_and_redacts(monkeypatch):
    from fastapi import HTTPException

    from src.domains.mgmt.admin import sandbox_providers as sp

    pid = _mk_provider()
    sid = "audit-sbx-" + uuid.uuid4().hex[:10]
    _patch_kill_happy(
        monkeypatch, pid, ok=False,
        error="worker 401: api_key=sk-live-SECRET123 token=bearer-TOPSECRET")
    try:
        with pytest.raises(HTTPException) as ei:
            sp.admin_global_sandbox_kill(pid, sid, admin=ADMIN)
        assert ei.value.status_code == 503
        detail = _audit("admin_sandbox_kill_failed")
        assert detail["outcome"] == "failed"
        assert detail["provider_id"] == pid
        assert detail["sandbox_id"] == sid
        assert detail["job_id"] == "kill-job-audit"
        assert "api_key=***" in detail["error"]
        assert "sk-live-SECRET123" not in detail["error"]
        assert "bearer-TOPSECRET" not in detail["error"]
    finally:
        _cleanup_audit(provider_ids=(pid,))


def test_redrive_writes_audit_actor_object_result():
    from src.domains.mgmt.admin.global_workers_jobs import admin_redrive_job

    pid = _mk_provider()
    jid = _mk_job(pid)
    try:
        out = admin_redrive_job(jid, admin=ADMIN)
        assert out["redriven"] is True and out["status"] == "queued"
        detail = _audit("admin_job_redriven")
        assert detail["job_id"] == jid
        assert detail["provider_id"] == pid
        assert detail["job_type"] == "probe"
        assert detail["status"] == "queued"
        assert detail["actor"] == "console-admin"
        assert detail["operator"] == "console-admin"
        assert detail["outcome"] == "ok"
    finally:
        _cleanup_audit(provider_ids=(pid,), job_ids=(jid,))


def test_redrive_failure_audits_failed_action():
    from fastapi import HTTPException

    from src.domains.mgmt.admin.global_workers_jobs import admin_redrive_job

    missing = "audit-job-missing-" + uuid.uuid4().hex[:10]
    with pytest.raises(HTTPException) as ei:
        admin_redrive_job(missing, admin=ADMIN)
    assert ei.value.status_code == 404
    detail = _audit("admin_job_redrive_failed")
    assert detail["outcome"] == "failed"
    assert detail["job_id"] == missing
    assert "JOB_NOT_FOUND" in detail["error"]


def test_redrive_not_redrivable_audits_failed_with_status():
    from fastapi import HTTPException

    from src.domains.mgmt.admin.global_workers_jobs import admin_redrive_job

    pid = _mk_provider()
    jid = _mk_job(pid, status="succeeded")
    try:
        with pytest.raises(HTTPException) as ei:
            admin_redrive_job(jid, admin=ADMIN)
        assert ei.value.status_code == 409
        detail = _audit("admin_job_redrive_failed")
        assert detail["job_id"] == jid
        assert detail["status"] == "succeeded"
        assert "not redrivable" in detail["error"]
    finally:
        _cleanup_audit(provider_ids=(pid,), job_ids=(jid,))


def test_audit_failure_does_not_block_business(monkeypatch):
    """log_audit 抛错时三处写操作仍成功（try/except + log.warning）。"""
    from src.domains.mgmt.admin import global_workers_jobs as jobs
    from src.domains.mgmt.admin import global_workers_templates as tpl
    from src.domains.mgmt.admin import sandbox_providers as sp
    from src.domains.mgmt.auth import audit as auth_audit

    monkeypatch.setattr(auth_audit, "log_audit",
                        lambda *_a, **_k: (_ for _ in ()).throw(
                            RuntimeError("audit db down")))

    pid = _mk_provider()
    tid = _mk_template(pid)
    jid = _mk_job(pid)
    sid = "audit-sbx-" + uuid.uuid4().hex[:10]
    _patch_kill_happy(monkeypatch, pid)
    try:
        published = tpl.admin_publish_template(
            pid, tid, tpl.TemplatePublishBody(engine_types=["codex"]), admin=ADMIN)
        assert published["review_status"] == "published"

        killed = sp.admin_global_sandbox_kill(pid, sid, admin=ADMIN)
        assert killed["status"] == "killed"

        redriven = jobs.admin_redrive_job(jid, admin=ADMIN)
        assert redriven["redriven"] is True and redriven["status"] == "queued"
    finally:
        _cleanup_audit(provider_ids=(pid,), job_ids=(jid,))

# ----------------------------------------------------------------------------
# 合并自 tests/mgmt/test_admin_global_worker_template_delete.py（同族用例；函数体未改动）。
# ----------------------------------------------------------------------------

P = "r3-tpl-provider"


TPL_CONFLICT = "r3-tpl-published-ready"


TPL_MISSING = "r3-tpl-missing"


TPL_KEEP_READY = "r3-tpl-keep-ready"


TPL_MISSING_DRAFT = "r3-tpl-missing-draft"


TPL_MISSING_PUBLISHED = "r3-tpl-missing-published"


ALL_TPL = (TPL_CONFLICT, TPL_MISSING, TPL_KEEP_READY,
           TPL_MISSING_DRAFT, TPL_MISSING_PUBLISHED)


NOW = "2026-12-22T00:00:00+00:00"


def _cleanup_tpl():
    with db_registry.cursor_for("mgmt", write=True) as c:
        for tid in ALL_TPL:
            c.execute("DELETE FROM grape_t_engine_template_binding WHERE template_id=?", (tid,))
            c.execute("DELETE FROM grape_t_sandbox_templates WHERE id=?", (tid,))
        c.execute("DELETE FROM grape_t_engine_template_binding WHERE provider_id=?", (P,))
        c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?", (P,))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (P,))


def _seed_provider():
    # runtime_credential_id=0 → admin 直连、尚未接入 Worker 的全局 Provider
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (P,))
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_config "
            "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
            "max_sandboxes, updated_by, runtime_credential_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (P, P, "cubesandbox", "https://cube.example.test", "", "{}", 1, 10,
             "r3-test", 0))


def _insert_template(tid, review_status, source_status):
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_engine_template_binding WHERE template_id=?", (tid,))
        c.execute("DELETE FROM grape_t_sandbox_templates WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO grape_t_sandbox_templates "
            "(id, name, provider_id, template_id, alias, description, engines, "
            "preinstalled, disk_size_mb, enabled, created_at, updated_at, created_by, "
            "updated_by, review_status, source_status, probe_status) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, tid, P, "ref-" + tid, "", "", "[]", "", 0, 1,
             NOW, NOW, "r3-test", "r3-test", review_status, source_status, "ok"))


def _insert_binding(tid, engine="hermes"):
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute(
            "INSERT INTO grape_t_engine_template_binding "
            "(id, provider_id, engine_type, template_id, status, engine_version, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            ("bind-" + tid + "-" + engine, P, engine, tid, "active", "", NOW, NOW))


def _template_exists(tid) -> bool:
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT COUNT(*) FROM grape_t_sandbox_templates WHERE id=?", (tid,))
        return int(c.fetchone()[0]) == 1


def _binding_count(tid) -> int:
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT COUNT(*) FROM grape_t_engine_template_binding WHERE template_id=?",
                  (tid,))
        return int(c.fetchone()[0])


@pytest.fixture()
def client():
    app = FastAPI()
    app.include_router(gw.router, prefix="/api/admin")
    app.dependency_overrides[require_admin] = _admin
    _cleanup_tpl()
    _seed_provider()
    try:
        yield TestClient(app)
    finally:
        _cleanup_tpl()


def test_delete_published_ready_conflicts_and_keeps_row(client):
    _insert_template(TPL_CONFLICT, "published", "ready")
    _insert_binding(TPL_CONFLICT)

    r = client.delete(f"/api/admin/global-workers/{P}/templates/{TPL_CONFLICT}")
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["error_code"] == "TEMPLATE_IN_USE"
    assert _template_exists(TPL_CONFLICT), "409 分支不得删除模板行"
    assert _binding_count(TPL_CONFLICT) == 1, "409 分支不得删除引擎绑定"


def test_delete_missing_removes_template_and_binding(client):
    _insert_template(TPL_MISSING, "draft", "missing")
    _insert_binding(TPL_MISSING)

    r = client.delete(f"/api/admin/global-workers/{P}/templates/{TPL_MISSING}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["deleted"] is True
    assert body["template_id"] == TPL_MISSING
    assert body["template_ref"] == "ref-" + TPL_MISSING
    assert not _template_exists(TPL_MISSING), "missing 模板行必须删除"
    assert _binding_count(TPL_MISSING) == 0, "引擎绑定必须同删"


def test_cleanup_missing_only_removes_missing_and_is_idempotent(client):
    # 两条 missing（draft / 陈旧 published），一条 ready 必须保留
    _insert_template(TPL_MISSING_DRAFT, "draft", "missing")
    _insert_binding(TPL_MISSING_DRAFT)
    _insert_template(TPL_MISSING_PUBLISHED, "published", "missing")
    _insert_binding(TPL_MISSING_PUBLISHED, engine="claude")
    _insert_template(TPL_KEEP_READY, "draft", "ready")
    _insert_binding(TPL_KEEP_READY)

    r = client.post(f"/api/admin/global-workers/{P}/templates/cleanup-missing")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["deleted"] == 2, body
    assert {t["template_id"] for t in body["templates"]} == {
        TPL_MISSING_DRAFT, TPL_MISSING_PUBLISHED}

    assert not _template_exists(TPL_MISSING_DRAFT)
    assert not _template_exists(TPL_MISSING_PUBLISHED)
    assert _binding_count(TPL_MISSING_DRAFT) == 0
    assert _binding_count(TPL_MISSING_PUBLISHED) == 0
    assert _template_exists(TPL_KEEP_READY), "ready 模板不得被清理"
    assert _binding_count(TPL_KEEP_READY) == 1

    second = client.post(f"/api/admin/global-workers/{P}/templates/cleanup-missing")
    assert second.status_code == 200
    assert second.json() == {"deleted": 0, "templates": []}, "清理必须幂等"
