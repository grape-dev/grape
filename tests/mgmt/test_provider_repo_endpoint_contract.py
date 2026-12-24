"""收敛后的 admin / settings 组合契约测试（真实应用库）。

目的不是重复既有 P1-4/P2-6 用例的语义断言，而是钉住**收敛本身**：Provider 读/写改经
``provider_credential_ref`` 之后，admin 管理面与 settings 用户面在同一份数据上仍然
给出同一结论（primary 映射优先、悬空标记待修复、普通用户面不泄露数字凭据 id），
且列表字段/分页结构不变。

覆盖：
  · mapping-only Provider（旧列 0、映射有 primary）：admin 面 primary_credential_id /
    worker 行、settings 面 credential_name / credential_ref_state、configs 面
    runtime_credential_id / provider_uid，以及两个可见性函数；
  · 悬空 Provider（映射指向已删凭据）：admin 待修复桶 + orphan worker、settings 面
    missing 且不返回数字 id、configs 面 missing；
  · 列表分页结构（page/page_size/total）与可见性过滤仍然生效。
"""
import json
import uuid
from datetime import datetime, timezone

from src.domains.mgmt import provider_credential_ref as repo
from src.domains.mgmt.admin import sandbox_providers as sp
from src.domains.mgmt.routes import settings as st

ADMIN = {"id": 9, "username": "console-admin", "token_type": "admin"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _mk_credential(owner="repo-owner", scope="user", platform="cubesandbox"):
    from src.kernel.session_manager import db, db_lock

    _name = f"repo-{uuid.uuid4().hex[:10]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials "
            "(token_hash, name, cred_type, platform, status, scope, owner_name, "
            "credential_uid, last_seen_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (f"sha-{uuid.uuid4().hex}", _name, "sandbox", platform, "active",
             scope, owner, str(uuid.uuid4()), _now()))
        cid = int(c.lastrowid)
        db.commit()
    return cid, _name


def _mk_provider(pid, runtime_credential_id=0, platform="cubesandbox", name="repo-provider"):
    from src.kernel.session_manager import db, db_lock

    now = _now()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_config "
            "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
            "max_sandboxes, runtime_credential_id, provider_uid, template_governance, "
            "created_at, updated_at, updated_by, validation_status, validation_error, "
            "validated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, name, platform, f"https://{platform}.test", "enc:key", "{}", 1,
             10, int(runtime_credential_id or 0), str(uuid.uuid4()), "review",
             now, now, "tester", "", "", ""))
        db.commit()


def _bind(pid, cid, role="primary"):
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_workers "
            "(provider_id, credential_id, role, created_by, created_at) VALUES (?,?,?,?,?)",
            (pid, int(cid), role, "tester", _now()))
        db.commit()


def _cleanup(provider_ids=(), credential_ids=()):
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        for pid in provider_ids:
            c.execute("DELETE FROM grape_t_engine_template_binding WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        for cid in credential_ids:
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE credential_id=?", (cid,))
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        db.commit()


def _provider_view(rows, pid):
    """按 provider_id / id 取唯一行；缺失返回 None（断言点显式失败）。"""
    return next((r for r in rows if str(r.get("provider_id") or r.get("id")) == pid), None)


def test_mapping_only_provider_agrees_across_admin_and_settings():
    """旧列 0 + primary 映射：两个面解析到同一凭据，字段/状态一致。"""
    pid = f"prv-{uuid.uuid4().hex[:12]}"
    _mk_provider(pid, runtime_credential_id=0)
    cid, cname = _mk_credential(owner="repo-owner", scope="global")
    _bind(pid, cid, "primary")
    user = {"id": 7, "username": "repo-owner", "token_type": "user"}
    try:
        # 单一事实源：三个入口同一结果。
        assert repo.resolve_provider_credential_id(pid) == cid
        assert st._sb_provider_credential_id(pid) == cid

        # admin 面（provider_inventory_rows + provider_worker_rows 经仓库读取）。
        inv = sp.admin_list_sandbox_inventory(admin=ADMIN)
        prow = _provider_view(inv["providers"], pid)
        assert prow is not None, pid
        assert prow["primary_credential_id"] == cid
        assert prow["credential_ref_state"] == "ok"
        worker = next(w for w in inv["workers"] if str(w.get("provider_id")) == pid)
        assert int(worker["credential_id"]) == cid
        assert worker["credential_ref_state"] == "ok"
        assert worker["orphan"] is False

        # settings 用户面（provider_list_rows + cred brief 合并）。
        out = st.list_sandbox_providers(page=1, page_size=200, user=user)
        srow = _provider_view(out["providers"], pid)
        assert srow is not None, pid
        assert srow["credential_ref_state"] == "ok"
        assert srow["credential_name"] == cname
        # 普通用户面不返回数字凭据 id（P2-6 口径不变）。
        assert srow["runtime_credential_id"] == 0
        assert srow["scope"] == "global"

        # settings configs 面（provider_config_rows dict 化 + provider_uid 探列）。
        cfgs = st.list_provider_configs(user=ADMIN)["configs"]
        crow = _provider_view(cfgs, pid)
        assert crow is not None, pid
        assert crow["runtime_credential_id"] == cid
        assert crow["credential_ref_state"] == "ok"
        assert crow.get("provider_uid")

        # 可见性语义未变：global 凭据 Provider 对登录用户只读可见；
        # 管理面（configs / owner 判定）仍只认凭据 owner。
        assert st._provider_visible_to_user(pid, user) is True
        assert st._provider_config_owner_visible(pid, user) is True
        other = {"id": 8, "username": "someone-else", "token_type": "user"}
        assert st._provider_config_owner_visible(pid, other) is False
        assert st._provider_visible_to_user(pid, other) is True
    finally:
        _cleanup(provider_ids=(pid,), credential_ids=(cid,))


def test_dangling_provider_keeps_repair_bucket_and_hides_numeric_id():
    """悬空映射：admin 待修复桶不变；settings 面 missing 且不泄露数字 id。"""
    dangling = 987654321
    pid = f"prv-{uuid.uuid4().hex[:12]}"
    _mk_provider(pid, runtime_credential_id=0)
    _bind(pid, dangling, "primary")
    plain = {"id": 7, "username": "plain-user", "token_type": "user"}
    try:
        # admin 面：悬空 Provider 必须留在待修复桶（否则后台无清理入口）。
        inv = sp.admin_list_sandbox_inventory(admin=ADMIN)
        prow = _provider_view(inv["providers"], pid)
        assert prow is not None, "悬空 Provider 从管理台消失"
        assert prow["credential_ref_state"] == "missing"
        worker = next(w for w in inv["workers"] if str(w.get("provider_id")) == pid)
        assert worker["credential_ref_state"] == "missing"
        assert worker["worker_state"] == "missing"
        assert worker["worker_available"] is False
        assert worker["orphan"] is True
        assert worker["name"] == ""  # 不合成 credential-<id> 假名

        # settings 面：missing + 数字 id 归零，响应体里不出现悬空 id。
        out = st.list_sandbox_providers(page=1, page_size=200, user=plain)
        srow = _provider_view(out["providers"], pid)
        assert srow is not None, "悬空 Provider 从用户面消失（应由平台级过滤承接）"
        assert srow["credential_ref_state"] == "missing"
        assert srow["runtime_credential_id"] == 0
        assert str(dangling) not in json.dumps(out)

        cfgs = st.list_provider_configs(user=ADMIN)["configs"]
        crow = _provider_view(cfgs, pid)
        assert crow is not None, pid
        assert crow["credential_ref_state"] == "missing"

        # 仓库层：悬空映射仍被如实读出（不猜、不伪造），由上层标 missing。
        assert repo.resolve_provider_credential_id(pid) == dangling
        from src.kernel.bulk_read import reader
        with reader() as c:
            assert repo.provider_ids_by_credential(c, dangling) == [pid]
            assert repo.provider_worker_count(c, pid) == 1
    finally:
        _cleanup(provider_ids=(pid,))


def test_settings_provider_list_paging_structure_unchanged():
    """分页结构（total/page/page_size/providers）与过滤仍按旧口径。"""
    res = st.list_sandbox_providers(page=1, page_size=1,
                                    user={"id": 1, "username": "x", "token_type": "admin"})
    assert set(res) == {"providers", "total", "page", "page_size"}
    assert res["page"] == 1 and res["page_size"] == 1
    assert len(res["providers"]) <= 1
    assert isinstance(res["total"], int)