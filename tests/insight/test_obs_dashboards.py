"""用户自定义看板。

覆盖 §6.1 一期验收的服务端侧：
- catalog visibility 裁剪（普通用户看不到 admin 级 metric）
- 保存校验：未知 metric/type/binding 键、越界 layout、组件数上限、越权 repo 过滤值、多值逗号
- 作用域鉴权矩阵：个人级（他人 404）、仓库级（成员只读、owner/repo-admin 可写）、预置不可改
- 软删后列表不可见
- 未知 metric/type 渲染层契约（数据层给可见错误标记，不静默丢弃）

纯函数层用假 user dict + monkeypatch 隔离 DB 与仓库可见性（本机共享库不可作判据，
断言全部按自建对象过滤——参照 tests/insight 既有惯例）。
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest  # noqa: E402

from src.domains.insight.observability import dashboard_catalog as dc  # noqa: E402
from src.domains.insight.observability import dashboard_store as ds  # noqa: E402


USER = {"id": "u1", "username": "alice", "org_id": "o1", "org_role": "member"}
ADMIN = {"id": "u2", "username": "boss", "org_id": "o1", "org_role": "owner"}
OTHER = {"id": "u3", "username": "bob", "org_id": "o1", "org_role": "member"}

VALID_LAYOUT = {
    "schema_version": 1,
    "title": "我的质量看板",
    "grid": {"cols": 12},
    "components": [
        {"id": "c1", "type": "line", "binding": {
            "metric": "task_success_rate", "range": "7d",
            "dims": {"repo": "gitcode:acme/web"}}, "layout": {"x": 0, "y": 0, "w": 6, "h": 8}},
        {"id": "c2", "type": "kpi", "binding": {
            "metric": "task_done", "range": "24h"}, "layout": {"x": 6, "y": 0, "w": 3, "h": 4}},
    ],
}


@pytest.fixture
def fake_scope(monkeypatch):
    """仓库可见性：USER/ADMIN 可见 acme/*；OTHER 可见 other/*。repo admin：ADMIN 对 acme/*。"""
    visible = {
        "u1": ["gitcode:acme/web"],
        "u2": ["gitcode:acme/web"],
        "u3": ["gitcode:other/svc"],
    }
    admins = {"u2": ["gitcode:acme/web"]}

    def fake_visible_repo_keys(user):
        return set(visible.get(str(user.get("id")), []))

    def fake_scope_keys(user, repo):
        vis = fake_visible_repo_keys(user)
        from src.kernel.repo_key import to_repo_key, repo_key_candidates
        try:
            want = set(repo_key_candidates(to_repo_key(repo)))
        except Exception:
            raise Exception("RepoNotVisible")
        if not (want & vis):
            raise Exception("RepoNotVisible")
        return sorted(want & vis)

    def fake_is_admin(user, repo_key):
        return to_full(repo_key) in admins.get(str(user.get("id")), [])

    def to_full(repo_key):
        from src.kernel.repo_key import to_repo_key
        try:
            return to_repo_key(repo_key)
        except Exception:
            return repo_key

    def _safe_scope(fn, user, rk):
        try:
            fn(user, rk)
            return True
        except Exception:
            return False

    monkeypatch.setattr(ds, "_visible_repo_keys", fake_visible_repo_keys)
    monkeypatch.setattr(ds, "visible_repo_of",
                        lambda user, rk: _safe_scope(fake_scope_keys, user, rk) if rk else False)
    monkeypatch.setattr(ds, "_is_repo_admin", fake_is_admin)
    return {"visible": visible, "admins": admins}


# ---------------------------------------------------------------- catalog（§6.1-1）

def test_catalog_visibility_filtering():
    user_cat = dc.visible_catalog(USER)
    assert "task_success_rate" in user_cat
    for admin_metric in ("runtimes_online", "engine_avail_online",
                         "engine_avail_total", "cascade_compensation"):
        assert admin_metric not in user_cat, f"admin metric leaked to member: {admin_metric}"
    admin_cat = dc.visible_catalog(ADMIN)
    for admin_metric in ("runtimes_online", "cascade_compensation"):
        assert admin_metric in admin_cat


def test_catalog_covers_all_rollup_metrics():
    """目录对账守卫：metric_rollup.ALL_METRICS 必须全部声明（防目录漏报）。"""
    from src.domains.insight.observability import metric_rollup
    assert set(dc._CATALOG) == set(metric_rollup.ALL_METRICS)


def test_catalog_payload_shape():
    payload = dc.catalog_payload(USER)
    assert "metrics" in payload and len(payload["metrics"]) >= 10
    for m in payload["metrics"]:
        assert {"metric", "dims", "unit", "aggregation", "visibility", "viz"} <= set(m)
        assert m["visibility"] == "user"   # USER 是 member


# ---------------------------------------------------------------- 保存校验（§6.1-2）

def _validate(layout, user=USER, scope=None):
    return ds.validate_layout(user, layout)


def test_validate_ok(fake_scope):
    norm = _validate(VALID_LAYOUT)
    assert norm["schema_version"] == 1
    assert len(norm["components"]) == 2
    assert norm["components"][0]["binding"]["dims"]["repo"] == "gitcode:acme/web"


def test_validate_unknown_metric(fake_scope):
    lay = json.loads(json.dumps(VALID_LAYOUT))
    lay["components"][0]["binding"]["metric"] = "no_such_metric"
    with pytest.raises(ds.LayoutValidationError) as e:
        _validate(lay)
    assert "unknown or not-visible metric" in e.value.reason


def test_validate_admin_metric_hidden_from_member(fake_scope):
    """admin 级 metric 对普通用户按不可见处理（M1 修复的行为锁）。"""
    lay = json.loads(json.dumps(VALID_LAYOUT))
    lay["components"][0]["binding"]["metric"] = "runtimes_online"
    lay["components"][0]["binding"].pop("dims", None)   # admin 级 metric dims=[]
    with pytest.raises(ds.LayoutValidationError) as e:
        _validate(lay)
    assert "unknown or not-visible metric" in e.value.reason
    # admin 用户可绑定
    _validate(lay, user=ADMIN)


def test_validate_unknown_component_type(fake_scope):
    lay = json.loads(json.dumps(VALID_LAYOUT))
    lay["components"][0]["type"] = "datatable"
    with pytest.raises(ds.LayoutValidationError) as e:
        _validate(lay)
    assert "unknown component type" in e.value.reason


def test_validate_unknown_binding_key(fake_scope):
    lay = json.loads(json.dumps(VALID_LAYOUT))
    lay["components"][0]["binding"]["evil"] = "rm -rf"
    with pytest.raises(ds.LayoutValidationError) as e:
        _validate(lay)
    assert "unknown binding key" in e.value.reason


def test_validate_component_count_limit(fake_scope):
    lay = json.loads(json.dumps(VALID_LAYOUT))
    lay["components"] = [
        {"id": f"c{i}", "type": "kpi", "binding": {"metric": "task_done", "range": "24h"},
         "layout": {"x": 0, "y": 0, "w": 1, "h": 1}} for i in range(13)
    ]
    with pytest.raises(ds.LayoutValidationError) as e:
        _validate(lay)
    assert "too many components" in e.value.reason


def test_validate_layout_out_of_bounds(fake_scope):
    lay = json.loads(json.dumps(VALID_LAYOUT))
    lay["components"][0]["layout"] = {"x": 10, "y": 0, "w": 6, "h": 4}   # 10+6>12
    with pytest.raises(ds.LayoutValidationError) as e:
        _validate(lay)
    assert "out of bounds" in e.value.reason


def test_validate_invisible_repo_filter_value(fake_scope):
    """保存自己不可见 repo 的过滤值 → 422（M4 修复的行为锁）。"""
    lay = json.loads(json.dumps(VALID_LAYOUT))
    lay["components"][0]["binding"]["dims"]["repo"] = "gitcode:secret/priv"
    with pytest.raises(ds.LayoutValidationError) as e:
        _validate(lay)
    assert "repo not visible" in e.value.reason


def test_validate_multivalue_dim_rejected(fake_scope):
    lay = json.loads(json.dumps(VALID_LAYOUT))
    lay["components"][0]["binding"]["dims"]["repo"] = "gitcode:acme/web,gitcode:acme/api"
    with pytest.raises(ds.LayoutValidationError) as e:
        _validate(lay)
    assert "multi-value not supported" in e.value.reason


def test_validate_split_by_not_in_dims(fake_scope):
    lay = json.loads(json.dumps(VALID_LAYOUT))
    lay["components"][0]["binding"]["split_by"] = "nonexistent"
    with pytest.raises(ds.LayoutValidationError) as e:
        _validate(lay)
    assert "split_by not allowed" in e.value.reason


def test_validate_reserved_keys_pass_through(fake_scope):
    """预留键位（link/params）原样保留、内容不校验（§3.4-5）。"""
    lay = json.loads(json.dumps(VALID_LAYOUT))
    lay["link"] = {"future": True}
    norm = _validate(lay)
    assert norm.get("link") == {"future": True}


# ---------------------------------------------------------------- 路由层错误映射（纯函数）

def test_route_registration():
    """6 条新路由必须在 app 里注册（catalog + dashboards CRUD）。"""
    import logging
    logging.disable(logging.CRITICAL)
    from src.api.main import app
    found = set()
    for r in app.routes:
        orig = getattr(r, "original_router", None)
        for sr in getattr(orig, "routes", []) if orig else []:
            p = getattr(sr, "path", "")
            if "dashboards" in p or p.endswith("/catalog"):
                found.add(p)
    paths = {p if isinstance(p, str) else p[1] for p in found}
    assert "/api/obs/q/metrics/catalog" in paths
    assert "/api/obs/dashboards" in paths
    assert "/api/obs/dashboards/{dashboard_id}" in paths


# ---------------------------------------------------------------- 存储层（内存库）

@pytest.fixture
def mem_db(monkeypatch):
    """内存 SQLite：dashboard_store 的表 + 隔离的 db/db_lock。"""
    import sqlite3
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    from src.domains.insight.schema_ddl import _OBS_DASHBOARD_LAYOUTS_DDL

    class Cur:
        def __init__(self, c): self._c = c
        def execute(self, sql, params=()):
            # SQLite 支持 AUTOINCREMENT；TEXT deleted_at IS NULL 判断兼容
            self._c.execute(sql, params)
            return self
        def fetchone(self): return self._c.fetchone()
        def fetchall(self): return self._c.fetchall()
        @property
        def lastrowid(self): return self._c.lastrowid
        @property
        def rowcount(self): return self._c.rowcount

    class Db:
        def cursor(self): return Cur(conn.cursor())
        def execute(self, sql): conn.execute(sql)
        def commit(self): conn.commit()

    class Lock:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(ds, "db", Db())
    monkeypatch.setattr(ds, "db_lock", Lock())
    conn.execute(_OBS_DASHBOARD_LAYOUTS_DDL.replace("AUTOINCREMENT", ""))
    return conn


def test_crud_and_scope_matrix(fake_scope, mem_db):
    """§6.1-3 鉴权矩阵（存储层）：
    - 他人个人级布局：读取/修改 404
    - 仓库级布局：成员可读（can_edit=False），非 admin 成员修改 404；repo admin 可修改
    - 预置看板：任何用户不可改
    - 软删后列表不可见
    """
    # owner 建个人级看板
    created = ds.create_dashboard(USER, "个人看板", "", VALID_LAYOUT)
    did = created["id"]
    # OTHER 不可见（个人级）
    with pytest.raises(ds.LayoutNotVisible):
        ds.get_dashboard(OTHER, did)
    # owner 自见且可编辑
    d = ds.get_dashboard(USER, did)
    assert d["can_edit"] is True
    # owner 更新
    upd = ds.update_dashboard(USER, did, None, VALID_LAYOUT)
    assert upd["id"] == did

    # 仓库级看板（repo_key=acme/web）
    repo_layout = json.loads(json.dumps(VALID_LAYOUT))
    repo_layout["components"][0]["binding"]["dims"]["repo"] = "gitcode:acme/web"
    repo_created = ds.create_dashboard(USER, "仓库看板", "gitcode:acme/web", repo_layout)
    rid = repo_created["id"]
    # OTHER（非 acme 成员）不可读 —— 404 语义（LayoutNotVisible）
    with pytest.raises(ds.LayoutNotVisible):
        ds.get_dashboard(OTHER, rid)

    # 模拟一个 acme 成员（非 admin）：可见、只读
    acme_member = {"id": "u4", "username": "carol", "org_id": "o1", "org_role": "member"}
    fake_scope["visible"]["u4"] = ["gitcode:acme/web"]
    # monkeypatch 在 fixture 内已生效；动态添加成员后重新读取
    d2 = ds.get_dashboard(acme_member, rid)
    assert d2["can_edit"] is False
    # A1/契约口径（help/api/16）：可见但非创建者且非仓库管理员 → 403（LayoutForbidden）
    with pytest.raises(ds.LayoutForbidden):
        ds.update_dashboard(acme_member, rid, None, VALID_LAYOUT)
    with pytest.raises(ds.LayoutForbidden):
        ds.delete_dashboard(acme_member, rid)

    # repo admin（ADMIN）可改
    upd2 = ds.update_dashboard(ADMIN, rid, None, repo_layout)
    assert upd2["id"] == rid

    # 平台预置：可见不可改
    preset_id = ds.ensure_default_dashboard("默认看板", VALID_LAYOUT)
    pd = ds.get_dashboard(OTHER, preset_id)
    assert pd["can_edit"] is False
    with pytest.raises(ds.LayoutForbidden):
        ds.update_dashboard(USER, preset_id, None, VALID_LAYOUT)

    # 列表：USER 见 个人+仓库+预置；OTHER 只见预置
    mine = ds.list_dashboards(USER)
    assert {d["name"] for d in mine} == {"个人看板", "仓库看板", "默认看板"}
    others = ds.list_dashboards(OTHER)
    assert {d["name"] for d in others} == {"默认看板"}

    # 软删后列表不可见 + 再读 404
    ds.delete_dashboard(USER, did)
    assert all(d["id"] != did for d in ds.list_dashboards(USER))
    with pytest.raises(ds.LayoutNotVisible):
        ds.get_dashboard(USER, did)

    # 预置幂等：重调不重复建
    again = ds.ensure_default_dashboard("默认看板", VALID_LAYOUT)
    assert again == preset_id


def test_repo_member_list_sees_other_created_repo_dashboard(fake_scope, mem_db):
    """仓库级看板由他人创建时，repo 成员 list 也必须可见（只读）。"""
    repo_layout = json.loads(json.dumps(VALID_LAYOUT))
    repo_layout["components"][0]["binding"]["dims"]["repo"] = "gitcode:acme/web"
    ds.create_dashboard(USER, "仓库看板", "gitcode:acme/web", repo_layout)
    fake_scope["visible"]["u4"] = ["gitcode:acme/web"]
    member = {"id": "u4", "username": "carol", "org_id": "o1", "org_role": "member"}
    rows = ds.list_dashboards(member)
    assert {d["name"] for d in rows} == {"仓库看板"}


def test_name_uniqueness_per_scope(fake_scope, mem_db):
    """同作用域同名拒绝（M8 唯一性，应用层）。"""
    ds.create_dashboard(USER, "dup", "", VALID_LAYOUT)
    with pytest.raises(ds.LayoutValidationError) as e:
        ds.create_dashboard(USER, "dup", "", VALID_LAYOUT)
    assert "already exists" in e.value.reason
    # 不同作用域可同名
    ds.create_dashboard(USER, "dup", "gitcode:acme/web", VALID_LAYOUT)


def test_create_invisible_repo_scope_rejected(fake_scope, mem_db):
    with pytest.raises(ds.LayoutValidationError) as e:
        ds.create_dashboard(USER, "越权作用域", "gitcode:secret/priv", VALID_LAYOUT)
    assert "repo not visible" in e.value.reason


# ---------------------------------------------------------------- 二期：table 组件（§4.3）

def test_validate_table_logs_ok(fake_scope):
    lay = {"schema_version": 1, "title": "表组件", "grid": {"cols": 12},
           "components": [
               {"id": "t1", "type": "table",
                "binding": {"source": "logs", "range": "24h",
                             "dims": {"repo": "gitcode:acme/web", "level": "ERROR"}},
                "layout": {"x": 0, "y": 0, "w": 12, "h": 8}}]}
    norm = _validate(lay)
    assert norm["components"][0]["binding"]["source"] == "logs"
    assert norm["components"][0]["binding"]["dims"]["level"] == "ERROR"


def test_validate_table_bad_source(fake_scope):
    lay = {"schema_version": 1, "title": "x", "grid": {"cols": 12},
           "components": [
               {"id": "t1", "type": "table",
                "binding": {"source": "metrics", "range": "24h"},
                "layout": {"x": 0, "y": 0, "w": 12, "h": 8}}]}
    with pytest.raises(ds.LayoutValidationError) as e:
        _validate(lay)
    assert "source must be logs|events" in e.value.reason


def test_validate_table_level_only_for_logs(fake_scope):
    lay = {"schema_version": 1, "title": "x", "grid": {"cols": 12},
           "components": [
               {"id": "t1", "type": "table",
                "binding": {"source": "events", "range": "24h", "dims": {"level": "ERROR"}},
                "layout": {"x": 0, "y": 0, "w": 12, "h": 8}}]}
    with pytest.raises(ds.LayoutValidationError) as e:
        _validate(lay)
    assert "level dim only allowed for logs" in e.value.reason


def test_validate_table_invisible_repo(fake_scope):
    lay = {"schema_version": 1, "title": "x", "grid": {"cols": 12},
           "components": [
               {"id": "t1", "type": "table",
                "binding": {"source": "logs", "range": "24h", "dims": {"repo": "gitcode:secret/x"}},
                "layout": {"x": 0, "y": 0, "w": 12, "h": 8}}]}
    with pytest.raises(ds.LayoutValidationError) as e:
        _validate(lay)
    assert "repo not visible" in e.value.reason


def test_validate_table_missing_source(fake_scope):
    """table 不带 source（只有 metric）→ 拒绝（防误配）。"""
    lay = json.loads(json.dumps(VALID_LAYOUT))
    lay["components"][0]["type"] = "table"
    with pytest.raises(ds.LayoutValidationError) as e:
        _validate(lay)
    assert "source must be logs|events" in e.value.reason


# ---------------------------------------------------------------- 二期：AG-UI 事件映射（§5）

def test_task_message_to_agui_events():
    """task_messages 行 → AG-UI 事件映射（纯函数，不碰库）。"""
    import logging
    logging.disable(logging.CRITICAL)
    from src.domains.insight.observability import task_events as te

    evs = te._msg_to_events("t_x", {"seq": 10, "type": "step_start", "content": "Step 1 started"})
    assert len(evs) == 1 and evs[0].type == "STEP_STARTED"
    assert evs[0].step_name == "10"
    assert evs[0].metadata["display"] == "Step 1 started"
    fin = te._msg_to_events("t_x", {"seq": 10, "type": "step_finish", "content": "done"})
    assert len(fin) == 1 and fin[0].type == "STEP_FINISHED"
    assert fin[0].step_name == evs[0].step_name

    evs = te._msg_to_events("t_x", {"seq": 11, "type": "text", "content": "hello"})
    types = [e.type for e in evs]
    assert types == ["TEXT_MESSAGE_START", "TEXT_MESSAGE_CONTENT", "TEXT_MESSAGE_END"]
    assert evs[1].delta == "hello"

    evs = te._msg_to_events("t_x", {"seq": 12, "type": "tool_use", "tool": "shell",
                                           "input_json": '{"cmd": "ls"}', "output": "ok"})
    types = [e.type for e in evs]
    assert types == ["TOOL_CALL_START", "TOOL_CALL_ARGS", "TOOL_CALL_END"]
    assert evs[0].tool_call_name == "shell"
    assert json.loads(evs[1].delta) == {"cmd": "ls"}

    evs = te._msg_to_events("t_x", {"seq": 13, "type": "error", "content": "boom"})
    assert evs[0].type == "RAW" and evs[0].event["kind"] == "error"

    # 未知类型 → 空列表（不炸、不静默产事件）
    assert te._msg_to_events("t_x", {"seq": 14, "type": "mystery"}) == []


def test_agui_encoder_frames():
    """EventEncoder 输出 SSE 帧形状（data: 行 + 事件 JSON）。"""
    import logging
    logging.disable(logging.CRITICAL)
    from src.domains.insight.observability import task_events as te
    from ag_ui.core import RunStartedEvent, PROTOCOL_VERSION
    enc = te.EventEncoder(accept="text/event-stream")
    frame = enc.encode(RunStartedEvent(threadId="t_1", runId="t_1",
                                        protocolVersion=PROTOCOL_VERSION, timestamp=1))
    assert "data:" in frame and "RUN_STARTED" in frame


def test_task_events_route_registered():
    """SSE 路由必须在 app 注册。"""
    import logging
    logging.disable(logging.CRITICAL)
    from src.api.main import app
    found = set()
    for r in app.routes:
        orig = getattr(r, "original_router", None)
        for sr in getattr(orig, "routes", []) if orig else []:
            p = getattr(sr, "path", "")
            if "/tasks/" in p and p.endswith("/events"):
                found.add(p)
    assert found == {"/api/obs/tasks/{task_id}/events"}


# ---------------------------------------------------------------- 二期：对话生成（§4.1 档2）

def test_generate_prompt_covers_visible_catalog(fake_scope, monkeypatch):
    """prompt 必须只含调用者可见 metric（admin 级不进 prompt）。"""
    import logging
    logging.disable(logging.CRITICAL)
    from src.domains.insight.observability import dashboard_generate as gen
    block = gen._catalog_prompt_block(USER)
    assert "task_success_rate" in block
    assert "runtimes_online" not in block          # admin 级不进 member 的 prompt
    block_admin = gen._catalog_prompt_block(ADMIN)
    assert "runtimes_online" in block_admin


@pytest.fixture
def generate_env(monkeypatch):
    monkeypatch.setenv("GRAPE_OBS_DASHBOARD_GENERATE_TIMEOUT_SECONDS", "30")
    monkeypatch.setenv("GRAPE_OBS_DASHBOARD_GENERATE_MAX_PROMPT_CHARS", "4000")
    return {
        "timeout": 30,
        "max_prompt_chars": 4000,
    }


def test_generate_extract_json_tolerates_noise():
    import logging
    logging.disable(logging.CRITICAL)
    from src.domains.insight.observability import dashboard_generate as gen
    obj = gen._extract_json('好的，这是结果：\n```json\n{"title": "x", "components": []}\n```')
    assert obj["title"] == "x"
    with pytest.raises(gen.GenerateError):
        gen._extract_json("完全没有 JSON 的输出")
    with pytest.raises(gen.GenerateError):
        gen._extract_json("前置 [1,2,3] 不是对象")


def test_generate_validates_llm_output(fake_scope, generate_env, monkeypatch):
    """LLM 输出必须过 validate_layout 同一校验：非法 metric → GenerateError，不落库。"""
    import logging
    logging.disable(logging.CRITICAL)
    from src.domains.insight.observability import dashboard_generate as gen

    bad_output = '{"title": "x", "components": [{"id": "c1", "type": "line", "binding": {"metric": "no_such", "range": "24h"}, "layout": {"x": 0, "y": 0, "w": 6, "h": 8}}]}'
    monkeypatch.setattr(gen, "_hermes_generate", lambda p: bad_output)
    with pytest.raises(gen.GenerateError) as e:
        gen.generate_dashboard(USER, "随便什么需求")
    assert "保存校验" in e.value.reason


def test_generate_ok_flow(fake_scope, generate_env, monkeypatch):
    """合法生成 → 返回与 POST body 同形状（name/repo_key/layout 已规范化）。"""
    import logging
    logging.disable(logging.CRITICAL)
    from src.domains.insight.observability import dashboard_generate as gen

    good = ('{"title": "质量看板", "components": ['
            '{"id": "c1", "type": "line", "binding": {"metric": "task_success_rate", "range": "7d"},'
            ' "layout": {"x": 0, "y": 0, "w": 6, "h": 8}}]}')
    monkeypatch.setattr(gen, "_hermes_generate", lambda p: good)
    out = gen.generate_dashboard(USER, "看成功率")
    assert out["name"] == "质量看板"
    assert out["layout"]["components"][0]["binding"]["metric"] == "task_success_rate"


def test_generate_empty_request_rejected():
    import logging
    logging.disable(logging.CRITICAL)
    from src.domains.insight.observability import dashboard_generate as gen
    with pytest.raises(gen.GenerateError) as e:
        gen.generate_dashboard(USER, "  ")
    assert "需求描述为空" in e.value.reason


def test_generate_missing_config_disabled(fake_scope, monkeypatch):
    """未配置生成超时/prompt 上限环境变量时显式失败，不使用隐藏默认值。"""
    import logging
    logging.disable(logging.CRITICAL)
    from src.domains.insight.observability import dashboard_generate as gen
    monkeypatch.delenv("GRAPE_OBS_DASHBOARD_GENERATE_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("GRAPE_OBS_DASHBOARD_GENERATE_MAX_PROMPT_CHARS", raising=False)
    with pytest.raises(gen.GenerateError) as e:
        gen.generate_dashboard(USER, "x")
    assert "GRAPE_OBS_DASHBOARD_GENERATE_TIMEOUT_SECONDS" in e.value.reason


def test_generate_prompt_truncates_user_request():
    import logging
    logging.disable(logging.CRITICAL)
    from src.domains.insight.observability import dashboard_generate as gen
    p = gen._prompt("abcdef", "- metric", 3)
    assert "【用户需求】abc\n" in p
    assert "abcd" not in p


def test_generate_missing_id_autofilled(fake_scope, generate_env, monkeypatch):
    """LLM 漏 id → 自动补齐后过校验。"""
    import logging
    logging.disable(logging.CRITICAL)
    from src.domains.insight.observability import dashboard_generate as gen
    no_id = ('{"title": "t", "components": ['
             '{"type": "kpi", "binding": {"metric": "task_done", "range": "24h"},'
             ' "layout": {"x": 0, "y": 0, "w": 3, "h": 4}}]}')
    monkeypatch.setattr(gen, "_hermes_generate", lambda p: no_id)
    out = gen.generate_dashboard(USER, "x")
    assert out["layout"]["components"][0]["id"] == "c1"


def test_generate_route_registered():
    import logging
    logging.disable(logging.CRITICAL)
    from src.api.main import app
    found = set()
    for r in app.routes:
        orig = getattr(r, "original_router", None)
        for sr in getattr(orig, "routes", []) if orig else []:
            p = getattr(sr, "path", "")
            if "generate" in p:
                found.add(p)
    assert found == {"/api/obs/dashboards/generate",
                     "/api/obs/dashboards/generate/jobs/{job_id}"}


def test_task_events_store_unavailable_returns_500(monkeypatch):
    """存储故障 → 500；仅任务不存在/不可见才 404。"""
    import logging
    logging.disable(logging.CRITICAL)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.domains.insight.routes import dashboards as dash_routes
    from src.domains.runtime import public as runtime_public

    def boom(_task_id):
        raise RuntimeError("trace store down")

    monkeypatch.setattr(runtime_public, "trace_tasks_for_task", boom)
    app = FastAPI()
    app.include_router(dash_routes.router)
    app.dependency_overrides[dash_routes.require_org_member] = lambda: USER
    resp = TestClient(app).get("/api/obs/tasks/t1/events")
    assert resp.status_code == 500

# ---------------------------------------------------------------- 任务事件流鉴权矩阵（A9）

def _task_event_test_setup(monkeypatch):
    """建立最小 runtime/insight 测试数据（任务、runtime、凭据、仓库成员）。"""
    import logging
    logging.disable(logging.CRITICAL)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.domains.insight.observability import task_events as te
    from src.domains.insight.routes import dashboards as dash_routes
    from src.kernel.session_manager import db, db_lock

    repo_key = "gitcode:4774/demo"
    prefix = "t4774-%"
    def _clean():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id LIKE ?", (prefix,))
            c.execute("DELETE FROM agent_runtimes WHERE name LIKE 'b4774-%'")
            c.execute("DELETE FROM runtime_credentials WHERE name LIKE 'b4774-%'")
            c.execute("DELETE FROM user_repos WHERE repo_key IN (?, ?)",
                      (repo_key, "gitcode:4774/other"))
            c.execute("DELETE FROM managed_repos WHERE repo_key IN (?, ?)",
                      (repo_key, "gitcode:4774/other"))
            db.commit()

    _clean()
    monkeypatch.setenv("GRAPE_OBS_TASK_EVENTS_POLL_SECONDS", "0.01")
    monkeypatch.setenv("GRAPE_OBS_TASK_EVENTS_IDLE_CLOSE_MINUTES", "1")
    monkeypatch.setenv("GRAPE_OBS_TASK_EVENTS_MAX_STREAM_MINUTES", "1")

    async def _fake_stream(user, task_id, last_event_id=""):
        yield "data: ok\n\n"

    monkeypatch.setattr(te, "stream_task_events", _fake_stream)
    monkeypatch.setattr(te, "ag_ui_available", lambda: True)

    app = FastAPI()
    app.include_router(dash_routes.router)

    def _client(user):
        app.dependency_overrides[dash_routes.require_org_member] = lambda: user
        return TestClient(app)

    def _cred(name, owner_id, owner_name, device_name):
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, "
                "owner_name, owner_id, status) VALUES (?,?,?,?,?,?, 'active')",
                ("h-" + name, name, device_name, "user", owner_name, owner_id))
            cid = c.lastrowid
            db.commit()
            return cid

    def _runtime(name, credential_id):
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, "
                "status) VALUES (?,?,?,1,'online')",
                (credential_id, name, name))
            rid = c.lastrowid
            db.commit()
            return rid

    def _task(task_id, user_id, account, repo_key="gitcode:4774/demo", runtime_id=0):
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, status, "
                "account, user_id, repo_key, agent_type) "
                "VALUES (?,?,?,?, 'completed', ?,?,?, 'coding')",
                (task_id, "s-" + task_id, runtime_id, "p", account, user_id, repo_key))
            db.commit()

    def _repo_member(user_id):
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT OR IGNORE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
                "VALUES (?,?,?,?)", (repo_key, "4774", "demo", "4774/demo"))
            c.execute(
                "INSERT INTO user_repos (repo_key, user_id, is_join, is_admin) "
                "VALUES (?,?,1,0)", (repo_key, user_id))
            db.commit()

    return {
        "repo_key": repo_key,
        "cleanup": _clean,
        "client": _client,
        "cred": _cred,
        "runtime": _runtime,
        "task": _task,
        "repo_member": _repo_member,
    }


class TestTaskEventsAuthMatrix:
    def test_owner_platform_admin_repo_member_engine_credential_api_key_allowed(
            self, monkeypatch):
        env = _task_event_test_setup(monkeypatch)
        try:
            env["task"]("t4774-main", "u4774-owner", "owner4774")
            env["repo_member"]("u4774-member")
            env["repo_member"]("u4774-apikey")
            cid = env["cred"]("b4774-engine", "u4774-engine", "engine4774", "dev-4774")
            rid = env["runtime"]("b4774-runtime", cid)
            env["task"]("t4774-engine-task", "u4774-owner", "owner4774", runtime_id=rid)
            env["task"]("t4774-chat", "u4774-owner", "owner4774", repo_key="")
            env["task"]("t4774-apikey-task", "u4774-owner", "owner4774")

            identities = {
                "owner": {"id": "u4774-owner", "username": "owner4774"},
                "platform_admin": {"id": "admin-4774", "token_type": "admin"},
                "repo_member": {"id": "u4774-member", "username": "member4774"},
                "engine_credential": {"id": "u4774-engine", "username": "engine4774"},
                "api_key": {"id": "u4774-apikey", "username": "apikey4774",
                            "auth_type": "api_key"},
            }
            for label, user in identities.items():
                task_id = "t4774-engine-task" if label == "engine_credential" else (
                    "t4774-chat" if label == "owner" else "t4774-main")
                r = env["client"](user).get(f"/api/obs/tasks/{task_id}/events")
                assert r.status_code == 200, f"{label}: {r.status_code} {r.text}"

            r = env["client"](identities["owner"]).get(
                "/api/obs/tasks/t4774-chat/events")
            assert r.status_code == 200, r.text
        finally:
            env["cleanup"]()

    def test_non_owner_denied_404_and_api_key_without_repo_grant_denied(
            self, monkeypatch):
        env = _task_event_test_setup(monkeypatch)
        try:
            env["task"]("t4774-main", "u4774-owner", "owner4774")
            denied_user = {"id": "u4774-outsider", "username": "outsider4774"}
            r = env["client"](denied_user).get("/api/obs/tasks/t4774-main/events")
            assert r.status_code == 404, r.text
            missing = env["client"](denied_user).get("/api/obs/tasks/t4774-missing/events")
            assert missing.status_code == 404, missing.text

            apikey_denied = {"id": "u4774-apikey-denied", "username": "apikey_denied4774",
                             "auth_type": "api_key"}
            r2 = env["client"](apikey_denied).get("/api/obs/tasks/t4774-main/events")
            assert r2.status_code == 403, r2.text
        finally:
            env["cleanup"]()

    def test_stream_disabled_when_env_config_missing(self, monkeypatch):
        env = _task_event_test_setup(monkeypatch)
        try:
            monkeypatch.delenv("GRAPE_OBS_TASK_EVENTS_POLL_SECONDS", raising=False)
            env["task"]("t4774-owner", "u4774-owner", "owner4774")
            user = {"id": "u4774-owner", "username": "owner4774"}
            r = env["client"](user).get("/api/obs/tasks/t4774-owner/events")
            assert r.status_code == 503, r.text
            assert "GRAPE_OBS_TASK_EVENTS_POLL_SECONDS" in r.text
        finally:
            env["cleanup"]()

    def test_stream_config_parses_explicit_env(self, monkeypatch):
        from src.domains.insight.observability import task_events as te
        monkeypatch.setenv("GRAPE_OBS_TASK_EVENTS_POLL_SECONDS", "0.5")
        monkeypatch.setenv("GRAPE_OBS_TASK_EVENTS_IDLE_CLOSE_MINUTES", "2")
        monkeypatch.setenv("GRAPE_OBS_TASK_EVENTS_MAX_STREAM_MINUTES", "3")
        cfg = te.load_stream_config()
        assert cfg.poll_seconds == 0.5
        assert cfg.idle_close_minutes == 2.0
        assert cfg.max_stream_minutes == 3.0

def test_list_dashboards_chunks_visible_repo_keys_and_dedupes(monkeypatch, mem_db):
    """>400 visible repo keys cross SQL chunk boundary; all repo boards visible once."""
    from src.domains.insight.observability import dashboard_store as ds
    visible = {f"gitcode:org{i}/repo" for i in range(450)}
    monkeypatch.setattr(ds, "_visible_repo_keys", lambda u: set(visible))
    insert_sql = (
        "INSERT INTO grape_t_obs_dashboard_layouts "
        "(id, owner_user_id, repo_key, layout_json, schema_version, is_default, name, "
        " created_at, updated_at) VALUES (?, ?, ?, ?, 1, ?, ?, '', '')"
    )
    rows = [
        ("personal-1", USER["id"], "", json.dumps(VALID_LAYOUT), 0, "personal"),
        ("default-1", "other", "", json.dumps(VALID_LAYOUT), 1, "default"),
        ("repo-first", "other", "gitcode:org0/repo", json.dumps(VALID_LAYOUT), 0, "repo-0"),
        ("repo-chunk-edge", "other", "gitcode:org399/repo", json.dumps(VALID_LAYOUT), 0, "repo-399"),
        ("repo-next-chunk", "other", "gitcode:org400/repo", json.dumps(VALID_LAYOUT), 0, "repo-400"),
        ("repo-last", "other", "gitcode:org449/repo", json.dumps(VALID_LAYOUT), 0, "repo-449"),
        ("repo-not-visible", "other", "gitcode:org999/repo", json.dumps(VALID_LAYOUT), 0, "hidden"),
    ]
    for row in rows:
        mem_db.execute(insert_sql, row)
    mem_db.commit()
    got = ds.list_dashboards(USER)
    ids = [d["id"] for d in got]
    assert len(ids) == len(set(ids)), f"duplicate boards across chunks: {ids}"
    for expected in ("personal-1", "default-1", "repo-first", "repo-chunk-edge",
                     "repo-next-chunk", "repo-last"):
        assert expected in ids
    assert "repo-not-visible" not in ids


def test_validate_grid_cols_invalid_type_or_value_is_layout_error(fake_scope):
    for bad_grid in ({"cols": "abc"}, {"cols": 0}, {"cols": 3},
                     {"cols": None}, {"cols": []}, {"cols": True}, [], "grid"):
        lay = json.loads(json.dumps(VALID_LAYOUT))
        lay["grid"] = bad_grid
        with pytest.raises(ds.LayoutValidationError) as e:
            _validate(lay)
        assert "grid.cols" in e.value.reason


def test_list_dashboards_repo_filter_case_insensitive(monkeypatch, mem_db):
    from src.domains.insight.observability import dashboard_store as ds
    monkeypatch.setattr(ds, "_visible_repo_keys", lambda u: {"gitcode:acme/web"})
    mem_db.execute(
        "INSERT INTO grape_t_obs_dashboard_layouts "
        "(id, owner_user_id, repo_key, layout_json, schema_version, is_default, name, "
        " created_at, updated_at) VALUES (?, ?, ?, ?, 1, ?, ?, '', '')",
        ("repo-mixed", "other", "gitcode:Acme/Web", json.dumps(VALID_LAYOUT), 0, "r"))
    mem_db.commit()
    assert [d["id"] for d in ds.list_dashboards(
        USER, repo_key="gitcode:ACME/WEB")] == ["repo-mixed"]
    assert [d["id"] for d in ds.list_dashboards(
        USER, repo_key="ACME/web")] == ["repo-mixed"]


def test_update_dashboard_name_validation(fake_scope, mem_db):
    created = ds.create_dashboard(USER, "原名", "", VALID_LAYOUT)
    did = created["id"]
    with pytest.raises(ds.LayoutValidationError) as e:
        ds.update_dashboard(USER, did, "   ", VALID_LAYOUT)
    assert "name is required" in e.value.reason
    with pytest.raises(ds.LayoutValidationError) as e:
        ds.update_dashboard(USER, did, "n" * (ds.MAX_TITLE_LEN + 1), VALID_LAYOUT)
    assert "name too long" in e.value.reason
    out = ds.update_dashboard(USER, did, None, VALID_LAYOUT)
    assert out["name"] == "原名"


def test_task_events_limits_unset_are_unbounded(monkeypatch):
    from src.domains.insight.observability import task_events as te
    from src.domains.runtime import public as runtime_public
    for name in (te.FETCH_LIMIT_ENV, te.STEP_TEXT_MAX_ENV,
                 te.TOOL_RAW_MAX_ENV, te.RAW_CONTENT_MAX_ENV):
        monkeypatch.delenv(name, raising=False)
    long_text = "x" * 9000
    evs = te._msg_to_events("t", {"seq": 1, "type": "step_start", "content": long_text})
    assert evs[0].step_name == "1"
    assert evs[0].metadata["display"] == long_text
    evs = te._msg_to_events("t", {"seq": 2, "type": "tool_use", "tool": "x",
                                  "input_json": "not-json-" + long_text})
    assert json.loads(evs[1].delta)["_raw"] == "not-json-" + long_text
    evs = te._msg_to_events("t", {"seq": 3, "type": "reasoning", "content": long_text})
    assert evs[0].event["content"] == long_text
    captured = []
    monkeypatch.setattr(runtime_public, "trace_task_steps",
                        lambda tid, limit, after: captured.append((tid, limit, after)) or [])
    te._task_messages_after("t", 0)
    assert captured == [("t", None, 0)]


def test_task_events_limits_env_configured(monkeypatch):
    from src.domains.insight.observability import task_events as te
    from src.domains.runtime import public as runtime_public
    monkeypatch.setenv(te.FETCH_LIMIT_ENV, "2")
    monkeypatch.setenv(te.STEP_TEXT_MAX_ENV, "3")
    monkeypatch.setenv(te.TOOL_RAW_MAX_ENV, "4")
    monkeypatch.setenv(te.RAW_CONTENT_MAX_ENV, "5")
    captured = []
    monkeypatch.setattr(runtime_public, "trace_task_steps",
                        lambda tid, limit, after: captured.append(limit) or [])
    te._task_messages_after("t", 0)
    assert captured == [2]
    evs = te._msg_to_events("t", {"seq": 1, "type": "step_start", "content": "abcdef"})
    assert evs[0].step_name == "1"
    assert evs[0].metadata["display"] == "abc"
    evs = te._msg_to_events("t", {"seq": 2, "type": "tool_use", "tool": "x",
                                  "input_json": "raw123456"})
    assert json.loads(evs[1].delta)["_raw"] == "raw1"
    evs = te._msg_to_events("t", {"seq": 3, "type": "error", "content": "abcdefgh"})
    assert evs[0].event["content"] == "abcde"


@pytest.mark.parametrize("name", [
    "GRAPE_OBS_TASK_EVENTS_FETCH_LIMIT",
    "GRAPE_OBS_TASK_EVENTS_STEP_TEXT_MAX_CHARS",
    "GRAPE_OBS_TASK_EVENTS_TOOL_RAW_MAX_CHARS",
    "GRAPE_OBS_TASK_EVENTS_RAW_CONTENT_MAX_CHARS",
])
def test_task_events_limit_env_invalid_rejected(monkeypatch, name):
    from src.domains.insight.observability import task_events as te
    for bad in ("0", "-1", "abc", "1.5"):
        monkeypatch.setenv(name, bad)
        with pytest.raises(te.TaskEventsConfigError):
            te._optional_positive_int_env(name)
    monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GRAPE_OBS_TASK_EVENTS_POLL_SECONDS", "0.5")
    monkeypatch.setenv("GRAPE_OBS_TASK_EVENTS_IDLE_CLOSE_MINUTES", "1")
    monkeypatch.setenv("GRAPE_OBS_TASK_EVENTS_MAX_STREAM_MINUTES", "1")
    monkeypatch.setenv(name, "abc")
    with pytest.raises(te.TaskEventsConfigError):
        te.load_stream_config()


def test_trace_task_steps_unbounded_queries(monkeypatch):
    from src.domains.runtime import public as runtime_public
    calls = []
    monkeypatch.setattr(runtime_public, "read_all_any",
                        lambda name, params=(): calls.append((name, params)) or [])
    runtime_public.trace_task_steps("t1", None, 5)
    runtime_public.trace_task_steps("t1", None)
    assert calls == [
        ("trace_task_messages_after_all", ("t1", 5)),
        ("trace_task_messages_all", ("t1",)),
    ]


def test_task_messages_after_store_unavailable_raises(monkeypatch):
    from src.domains.insight.observability import task_events as te
    from src.domains.runtime import public as runtime_public

    def boom(_task_id):
        raise RuntimeError("trace store down")

    monkeypatch.setattr(runtime_public, "trace_task_steps", boom)
    with pytest.raises(te.TaskEventsStoreUnavailable):
        te._task_messages_after("t1", 0)


def test_task_events_stream_store_failure_no_run_finished(monkeypatch):
    import asyncio
    from src.domains.insight.observability import task_events as te
    monkeypatch.setattr(te, "assert_task_visible", lambda user, task_id: {})
    monkeypatch.setattr(te, "load_stream_config",
                        lambda: te.StreamConfig(0.001, 1, 1))

    def boom(*_a, **_kw):
        raise te.TaskEventsStoreUnavailable("t1")

    monkeypatch.setattr(te, "_task_messages_after", boom)

    async def collect():
        out = []
        async for frame in te.stream_task_events(USER, "t1", ""):
            out.append(frame)
        return out

    frames = asyncio.run(collect())
    assert any("RUN_STARTED" in f for f in frames)
    assert not any("RUN_FINISHED" in f for f in frames)


def test_task_events_idle_running_task_keeps_waiting(monkeypatch):
    import asyncio
    from src.domains.insight.observability import task_events as te
    monkeypatch.setattr(te, "assert_task_visible", lambda user, task_id: {})
    monkeypatch.setattr(te, "load_stream_config",
                        lambda: te.StreamConfig(0.01, 0.0001, 1))
    message_calls = {"n": 0}
    late_msg = {"seq": 1, "type": "text", "content": "late"}

    def fake_messages(task_id, after_seq, limit=None):
        message_calls["n"] += 1
        if message_calls["n"] == 3:
            return [late_msg]
        return []

    monkeypatch.setattr(te, "_task_messages_after", fake_messages)
    row_calls = {"n": 0}

    def fake_row(task_id):
        row_calls["n"] += 1
        return {"id": task_id, "status": "running" if row_calls["n"] <= 2 else "completed"}

    monkeypatch.setattr(te, "_task_row", fake_row)

    async def collect():
        out = []
        async for frame in te.stream_task_events(USER, "t1", ""):
            out.append(frame)
        return out

    frames = asyncio.run(collect())
    assert any("late" in f for f in frames)
    assert any("RUN_FINISHED" in f for f in frames)


def test_task_events_route_accepts_last_event_id_header_and_query(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.domains.insight.routes import dashboards as dash_routes
    from src.domains.insight.observability import task_events as te
    seen = []

    async def fake_stream(user, task_id, last_event_id=""):
        seen.append((task_id, last_event_id))
        yield "data: ok\n\n"

    monkeypatch.setattr(te, "assert_task_visible", lambda user, task_id: {})
    monkeypatch.setattr(te, "ag_ui_available", lambda: True)
    monkeypatch.setattr(te, "load_stream_config",
                        lambda: te.StreamConfig(0.1, 1, 1))
    monkeypatch.setattr(te, "stream_task_events", fake_stream)
    app = FastAPI()
    app.include_router(dash_routes.router)
    app.dependency_overrides[dash_routes.require_org_member] = lambda: USER
    client = TestClient(app)
    r = client.get("/api/obs/tasks/t1/events", headers={"Last-Event-ID": "42"},
                   params={"last_event_id": "7"})
    assert r.status_code == 200
    r = client.get("/api/obs/tasks/t1/events", params={"last_event_id": "7"})
    assert r.status_code == 200
    r = client.get("/api/obs/tasks/t1/events", headers={"Last-Event-ID": "9"})
    assert r.status_code == 200
    assert seen == [("t1", "42"), ("t1", "7"), ("t1", "9")]


def test_update_and_create_route_name_and_grid_422(fake_scope, mem_db, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.domains.insight.routes import dashboards as dash_routes
    monkeypatch.setattr(ds, "_visible_repo_keys", lambda u: {"gitcode:acme/web"})
    monkeypatch.setattr(ds, "visible_repo_of",
                        lambda user, rk: bool(rk) and "acme/web" in str(rk))
    app = FastAPI()
    app.include_router(dash_routes.router)
    app.dependency_overrides[dash_routes.require_org_member] = lambda: USER
    client = TestClient(app)
    created = client.post("/api/obs/dashboards",
                          json={"name": "ok", "repo_key": "", "layout": VALID_LAYOUT})
    assert created.status_code == 200
    did = created.json()["id"]
    bad_grid = json.loads(json.dumps(VALID_LAYOUT))
    bad_grid["grid"]["cols"] = "abc"
    r = client.post("/api/obs/dashboards", json={"name": "g", "repo_key": "", "layout": bad_grid})
    assert r.status_code == 422
    r = client.put(f"/api/obs/dashboards/{did}",
                   json={"name": "", "repo_key": "", "layout": VALID_LAYOUT})
    assert r.status_code == 422
    r = client.put(f"/api/obs/dashboards/{did}",
                   json={"name": "n" * (ds.MAX_TITLE_LEN + 1), "repo_key": "",
                         "layout": VALID_LAYOUT})
    assert r.status_code == 422


def _generate_route_client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.domains.insight.routes import dashboards as dash_routes
    from src.domains.insight.observability import dashboard_generate as gen
    gen._JOBS.clear()
    app = FastAPI()
    app.include_router(dash_routes.router)
    app.dependency_overrides[dash_routes.require_org_member] = lambda: USER
    return TestClient(app)


def test_generate_request_path_does_not_call_hermes_synchronously(
        fake_scope, generate_env, monkeypatch):
    import threading
    import time
    from src.domains.insight.observability import dashboard_generate as gen
    started = threading.Event()
    release = threading.Event()
    calls = []
    good = ('{"title": "质量看板", "components": ['
            '{"id": "c1", "type": "line", "binding": {"metric": "task_success_rate", "range": "7d"},'
            ' "layout": {"x": 0, "y": 0, "w": 6, "h": 8}}]}')

    def fake_hermes(prompt):
        calls.append(prompt)
        started.set()
        release.wait(3)
        return good

    monkeypatch.setattr(gen, "_hermes_generate", fake_hermes)
    client = _generate_route_client()
    t0 = time.monotonic()
    resp = client.post("/api/obs/dashboards/generate", json={"request": "看成功率"})
    elapsed = time.monotonic() - t0
    assert resp.status_code == 202
    body = resp.json()
    assert body["job_id"] and body["status"] == "running"
    assert body["route"]["path"].endswith(body["job_id"])
    assert elapsed < 0.2
    assert started.wait(2)
    release.set()
    polled = None
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        polled = client.get(f"/api/obs/dashboards/generate/jobs/{body['job_id']}")
        if polled.status_code != 200 or polled.json().get("status") != "running":
            break
        time.sleep(0.01)
    assert polled is not None and polled.status_code == 200
    done = polled.json()
    assert done["status"] == "done"
    assert done["result"]["layout"]["components"][0]["binding"]["metric"] == "task_success_rate"
    assert len(calls) == 1


def test_generate_async_validation_error_polls_422(fake_scope, generate_env, monkeypatch):
    import time
    from src.domains.insight.observability import dashboard_generate as gen
    bad = ('{"title": "x", "components": [{"id": "c1", "type": "line", '
           '"binding": {"metric": "no_such", "range": "24h"}, '
           '"layout": {"x": 0, "y": 0, "w": 6, "h": 8}}]}')
    monkeypatch.setattr(gen, "_hermes_generate", lambda p: bad)
    client = _generate_route_client()
    resp = client.post("/api/obs/dashboards/generate", json={"request": "x"})
    assert resp.status_code == 202
    job_id = resp.json()["job_id"]
    polled = None
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        polled = client.get(f"/api/obs/dashboards/generate/jobs/{job_id}")
        if polled.status_code != 200:
            break
        if polled.json().get("status") != "running":
            break
        time.sleep(0.01)
    assert polled is not None and polled.status_code == 422
    assert "保存校验" in polled.text


def test_generate_request_acceptance_errors_return_422_without_hermes(
        fake_scope, generate_env, monkeypatch):
    from src.domains.insight.observability import dashboard_generate as gen
    calls = []
    monkeypatch.setattr(gen, "_hermes_generate", lambda p: calls.append(p) or "{}")
    client = _generate_route_client()
    r = client.post("/api/obs/dashboards/generate", json={"request": "   "})
    assert r.status_code == 422
    monkeypatch.delenv(gen.GENERATE_TIMEOUT_ENV, raising=False)
    r2 = client.post("/api/obs/dashboards/generate", json={"request": "x"})
    assert r2.status_code == 422
    assert calls == []
    r3 = client.get("/api/obs/dashboards/generate/jobs/unknown")
    assert r3.status_code == 404

