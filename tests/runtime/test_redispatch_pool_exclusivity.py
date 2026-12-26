import json
import sqlite3
import threading

import pytest

import src.api.db_setup as db_setup_mod
import src.domains.mgmt.user.db as user_db_mod
import src.domains.runtime.engine.engine_select as engine_select_mod
import src.domains.runtime.engine.service as service_mod
from src.api.db_setup import init_database
from src.domains.runtime.engine.engine_select import resolve_redispatch_pool
from src.domains.runtime.routes import events as events_route



def test_scene_selector_mode_clears_id_pool():
    ids, sel = resolve_redispatch_pool(
        scene_authoritative=True, scene_engine_ids="[]",
        scene_selector={"tags": ["scope:global"]},
        snapshot_engine_ids="[17382]", snapshot_selector="")
    assert ids == "", "selector 模式下 id 池必须为空，否则 claim 双闸门互斥"
    assert json.loads(sel) == {"tags": ["scope:global"]}


def test_scene_engine_list_mode_clears_stale_selector():
    ids, sel = resolve_redispatch_pool(
        scene_authoritative=True, scene_engine_ids="[17382]",
        scene_selector=None,
        snapshot_engine_ids="", snapshot_selector=json.dumps({"tags": ["scope:global"]}))
    assert ids == "[17382]"
    assert sel == "", "id 池模式下不得残留快照 selector"


def test_scene_unreadable_falls_back_to_snapshot():
    ids, sel = resolve_redispatch_pool(
        scene_authoritative=False, scene_engine_ids="", scene_selector=None,
        snapshot_engine_ids="", snapshot_selector=json.dumps({"tags": ["scope:repo"]}))
    assert ids == ""
    assert json.loads(sel) == {"tags": ["scope:repo"]}


def test_snapshot_with_both_pools_collapses_to_ids():
    ids, sel = resolve_redispatch_pool(
        scene_authoritative=False, scene_engine_ids="", scene_selector=None,
        snapshot_engine_ids="[17382]", snapshot_selector=json.dumps({"tags": ["scope:global"]}))
    assert ids == "[17382]"
    assert sel == ""


def test_scene_all_offline_keeps_fail_closed():
    ids, sel = resolve_redispatch_pool(
        scene_authoritative=True, scene_engine_ids=None,
        scene_selector=None, snapshot_engine_ids="[1]", snapshot_selector="")
    assert ids is None
    assert sel == ""


def test_selector_wins_over_all_offline_ids():
    ids, sel = resolve_redispatch_pool(
        scene_authoritative=True, scene_engine_ids=None,
        scene_selector={"tags": ["scope:global"]},
        snapshot_engine_ids="[17382]", snapshot_selector="")
    assert ids == "", "selector 模式下 id 池必须清空，哪怕快照/场景还残留 id 绑定"
    assert json.loads(sel) == {"tags": ["scope:global"]}


def test_empty_list_placeholder_is_not_a_pool():
    ids, sel = resolve_redispatch_pool(
        scene_authoritative=False, scene_engine_ids="", scene_selector=None,
        snapshot_engine_ids="[]", snapshot_selector=json.dumps({"tags": ["scope:repo"]}))
    assert ids == "[]"
    assert json.loads(sel) == {"tags": ["scope:repo"]}



OLD_ID_MODE = {"repo_key": "gitcode:o/r", "issue_id": "#12", "agent_type": "qa",
               "pool_engine_ids": "[17382]", "pool_selector": ""}
OLD_SELECTOR_MODE = {"repo_key": "gitcode:o/r", "issue_id": "#12", "agent_type": "qa",
                     "pool_engine_ids": "", "pool_selector": json.dumps({"tags": ["scope:global"]})}


def _patch_scene(monkeypatch, scene_id, ids, selector):
    monkeypatch.setattr("src.api.session_store.get_issue_scene",
                        lambda repo_key, issue_id: (scene_id, 0))
    monkeypatch.setattr(engine_select_mod, "get_scene_pool_engine_ids",
                        lambda *a, **kw: ids)
    monkeypatch.setattr(engine_select_mod, "get_scene_engine_selector",
                        lambda *a, **kw: selector)


def test_columns_selector_mode_after_engine_binding(monkeypatch):
    _patch_scene(monkeypatch, "sc-qa", ids="[17382]", selector=None)
    ids, sel, scene, _uid, auth = events_route._redispatch_pool_columns(OLD_SELECTOR_MODE)
    assert (scene, auth) == ("sc-qa", True)
    assert ids == "[17382]", "场景现行 id 池必须生效"
    assert sel == "", "旧快照 selector 必须被丢弃（否则双闸门互斥、无人认领）"


def test_columns_selector_mode_after_hot_switch(monkeypatch):
    _patch_scene(monkeypatch, "sc-qa", ids="", selector={"tags": ["scope:global"]})
    ids, sel, _scene, _uid, _auth = events_route._redispatch_pool_columns(OLD_ID_MODE)
    assert ids == "", "切到 selector 模式后 id 池必须清空"
    assert json.loads(sel) == {"tags": ["scope:global"]}, (
        "必须读场景现行 selector，不能沿用空快照（否则两列皆空退化成广播）")


def test_columns_without_scene_use_snapshot(monkeypatch):
    _patch_scene(monkeypatch, "", "", None)
    ids, sel, scene, _uid, auth = events_route._redispatch_pool_columns(OLD_SELECTOR_MODE)
    assert (scene, auth) == ("", False)
    assert ids == ""
    assert json.loads(sel) == {"tags": ["scope:global"]}


def test_columns_scene_read_crash_falls_back(monkeypatch):
    monkeypatch.setattr("src.api.session_store.get_issue_scene",
                        lambda repo_key, issue_id: ("sc-qa", 0))

    def _boom(*a, **kw):
        raise RuntimeError("scene query failed")

    monkeypatch.setattr(engine_select_mod, "get_scene_pool_engine_ids", _boom)
    ids, sel, _scene, _uid, auth = events_route._redispatch_pool_columns(OLD_SELECTOR_MODE)
    assert auth is False, "场景读失败必须标成非权威，交给快照兜底"
    assert ids == ""
    assert json.loads(sel) == {"tags": ["scope:global"]}



@pytest.fixture()
def env(tmp_path, monkeypatch):
    import src.session_manager as sm

    db_path = str(tmp_path / "redispatch_pool.db")
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "sqlite")
    for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_PORT", "DEVOPS_DB_USER",
               "DEVOPS_DB_PASSWORD", "DEVOPS_DB_NAME"):
        monkeypatch.delenv(_k, raising=False)
    monkeypatch.setenv("DEVOPS_DB_PATH", db_path)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    lock = threading.RLock()
    for mod in (sm, db_setup_mod, service_mod, user_db_mod):
        monkeypatch.setattr(mod, "db", conn, raising=True)
        monkeypatch.setattr(mod, "db_lock", lock, raising=True)
    init_database()
    yield conn
    conn.close()


def _row(conn, task_id):
    return conn.execute(
        "SELECT pool_engine_ids, pool_engine_uids, pool_selector FROM agent_tasks WHERE id=?",
        (task_id,)).fetchone()


def test_switched_to_selector_writes_only_selector(env, monkeypatch):
    _patch_scene(monkeypatch, "sc-qa", ids="", selector={"tags": ["scope:global"]})
    ids, sel, _scene, _uid, _auth = events_route._redispatch_pool_columns(OLD_ID_MODE)
    tid = service_mod.enqueue_task(
        agent_session_id="sess-rd", runtime_id=0, prompt="redispatch",
        repo_key="gitcode:o/r", agent_type="qa", pool_agent_type="qa", pool_tag="qa",
        pool_engine_ids=ids, pool_selector=sel)
    row_ids, row_uids, row_sel = _row(env, tid)
    assert (row_ids or "") == ""
    assert (row_uids or "") == ""
    assert json.loads(row_sel) == {"tags": ["scope:global"]}


def test_switched_to_engine_list_writes_only_ids(env, monkeypatch):
    _patch_scene(monkeypatch, "sc-qa", ids="[17382]", selector=None)
    ids, sel = events_route._redispatch_pool_columns(OLD_SELECTOR_MODE)[:2]
    tid = service_mod.enqueue_task(
        agent_session_id="sess-rd", runtime_id=0, prompt="redispatch",
        repo_key="gitcode:o/r", agent_type="qa", pool_agent_type="qa", pool_tag="qa",
        pool_engine_ids=ids, pool_selector=sel)
    row_ids, row_uids, row_sel = _row(env, tid)
    assert row_ids == "[17382]"
    assert (row_sel or "") == "", "id 池轨不得残留 selector（claim 双闸门互斥）"



import ast
import builtins


def _bound_names(fn):
    names = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            for a in getattr(node.args, "args", []) if hasattr(node, "args") else []:
                names.add(a.arg)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for a in node.names:
                names.add((a.asname or a.name).split(".")[0])
        elif isinstance(node, ast.Global) or isinstance(node, ast.Nonlocal):
            names.update(node.names)
    return names


def _loaded_names(fn):
    return {n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}


def test_redispatch_route_has_no_unbound_locals():
    src_path = __import__("pathlib").Path(events_route.__file__)
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    module_names = set()
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for a in node.names:
                module_names.add((a.asname or a.name).split(".")[0])
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            module_names.add(node.name)
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    module_names.add(t.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            module_names.add(node.target.id)
    fns = [n for n in ast.walk(tree)
           if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "redispatch_event"]
    assert fns, "events.py 里找不到 redispatch_event —— 路由被重命名了，守卫要同步"
    fn = fns[0]
    known = _bound_names(fn) | module_names | set(dir(builtins)) | {"__file__", "__name__"}
    missing = sorted(_loaded_names(fn) - known)
    assert not missing, f"redispatch_event 里存在未绑定的局部名（运行时 NameError）: {missing}"


def test_redispatch_enqueue_passes_named_columns():
    src_path = __import__("pathlib").Path(events_route.__file__)
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    fn = [n for n in ast.walk(tree)
          if isinstance(n, ast.FunctionDef) and n.name == "redispatch_event"][0]
    known = _bound_names(fn)
    calls = [n for n in ast.walk(fn)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "enqueue_task"]
    assert len(calls) >= 2, f"redispatch_event 里应有两处 enqueue_task（本机重试 + 终态重建），实际 {len(calls)}"
    for i, call in enumerate(calls):
        kws = {kw.arg: kw.value for kw in call.keywords if kw.arg}
        for key in ("pool_selector", "pool_engine_ids"):
            assert key in kws, f"第 {i+1} 处 enqueue_task 缺少 {key} 实参"
            val = kws[key]
            assert isinstance(val, ast.Name), (
                f"第 {i+1} 处 enqueue_task 的 {key} 是 {type(val).__name__}，"
                f"必须传解析后的局部名（禁止内联快照透传）")
            assert val.id in known, (
                f"第 {i+1} 处 enqueue_task 的 {key}={val.id} 在作用域内没有绑定来源（NameError）")



POOL_SEL = json.dumps({"tags": ["scope:global"]})


def test_claims_by_pool_true_for_resolved_selector():
    assert events_route._redispatch_claims_by_pool(POOL_SEL, "", False, True) is True
    assert events_route._redispatch_claims_by_pool(POOL_SEL, "[17382]", True, True) is True


def test_claims_by_pool_true_for_scene_engine_list():
    assert events_route._redispatch_claims_by_pool("", "[17382]", True, True) is True


def test_claims_by_pool_false_for_broadcast_and_snapshot_modes():
    assert events_route._redispatch_claims_by_pool("", "", True, True) is False
    assert events_route._redispatch_claims_by_pool("", "[]", True, True) is False
    assert events_route._redispatch_claims_by_pool("", None, True, True) is False
    assert events_route._redispatch_claims_by_pool("", "[17382]", False, True) is False
    assert events_route._redispatch_claims_by_pool("", "[17382]", True, False) is False


def test_redispatch_gates_do_not_key_on_snapshot_selector():

    def _is_snapshot_selector_call(node):
        return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get" and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "old"
                and node.args and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "pool_selector")

    def _writes_rid(if_node):
        body = if_node.body + (if_node.orelse or [])
        for stmt in body:
            for sub in ast.walk(stmt):
                if (isinstance(sub, ast.Name) and sub.id == "_rid"
                        and isinstance(sub.ctx, (ast.Store, ast.Del))):
                    return True
        return False

    src_path = __import__("pathlib").Path(events_route.__file__)
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    fn = [n for n in ast.walk(tree)
          if isinstance(n, ast.FunctionDef) and n.name == "redispatch_event"][0]
    hits = [n for n in ast.walk(fn) if isinstance(n, ast.If)
            and _writes_rid(n)
            and any(_is_snapshot_selector_call(sub) for sub in ast.walk(n.test))]
    assert not hits, (
        f"redispatch_event 里有 {len(hits)} 处决定 _rid 的 If 仍按旧快照 pool_selector 判定"
        f"（行号 {[h.lineno for h in hits]}）——应改用 _pool_only_253（生效池模式）")
    loads = [n for n in ast.walk(fn)
             if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id == "_pool_only_253"]
    assert len(loads) >= 2, (
        f"_pool_only_253 在 redispatch_event 里只被读了 {len(loads)} 处，"
        f"少于两条必须跳过的贴证闸门（session 主引擎回落 / pick_engine）")
    sel_loads = [n for n in ast.walk(fn)
                 if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id == "_sel_mode_253"]
    assert len(sel_loads) >= 1, (
        "tag-SQL 贴证必须按 _sel_mode_253（生效 selector 模式）跳过，而不是按快照键")



def test_pool_log_line_cleared_only_when_snapshot_had_ids():
    with_ids = events_route._redispatch_pool_log_line(
        {"pool_engine_ids": "[17382]"}, POOL_SEL, "", "sc-qa")
    assert "cleared (was [17382])" in with_ids
    empty = events_route._redispatch_pool_log_line(
        {"pool_engine_ids": ""}, POOL_SEL, "", "sc-qa")
    assert "no snapshot pool_engine_ids to clear" in empty
    placeholder = events_route._redispatch_pool_log_line(
        {"pool_engine_ids": "[]"}, POOL_SEL, "", "sc-qa")
    assert "no snapshot pool_engine_ids to clear" in placeholder


def test_pool_log_line_reports_stale_selector_and_stays_silent_for_broadcast():
    stale = events_route._redispatch_pool_log_line(
        {"pool_selector": POOL_SEL}, "", "[17382]", "sc-qa")
    assert "stale pool_selector dropped" in stale
    silent = events_route._redispatch_pool_log_line(
        {"pool_engine_ids": "", "pool_selector": ""}, "", "", "")
    assert silent == ""



def test_empty_tags_dict_is_not_selector_mode_and_keeps_id_pool():
    ids, sel = resolve_redispatch_pool(
        scene_authoritative=True, scene_engine_ids="[17382]",
        scene_selector={"tags": []},
        snapshot_engine_ids="", snapshot_selector="")
    assert ids == "[17382]", "空 tags 不能吞掉同节点的 id/uid 绑定"
    assert sel == ""


def test_empty_tags_dict_with_no_binding_still_fail_closed():
    ids, sel = resolve_redispatch_pool(
        scene_authoritative=True, scene_engine_ids=None,
        scene_selector={"tags": []}, snapshot_engine_ids="[1]", snapshot_selector="")
    assert ids is None
    assert sel == ""


def test_columns_empty_tags_read_id_pool(monkeypatch):
    monkeypatch.setattr("src.api.session_store.get_issue_scene",
                        lambda repo_key, issue_id: ("sc-qa", 0))
    monkeypatch.setattr(engine_select_mod, "get_scene_engine_selector",
                        lambda *a, **kw: {"tags": []})
    monkeypatch.setattr(engine_select_mod, "get_scene_pool_engine_ids",
                        lambda *a, **kw: "[17382]")
    ids, sel, _scene, _uid, auth = events_route._redispatch_pool_columns(OLD_SELECTOR_MODE)
    assert auth is True
    assert ids == "[17382]"
    assert sel == ""


def test_columns_selector_mode_does_not_read_id_pool(monkeypatch):
    monkeypatch.setattr("src.api.session_store.get_issue_scene",
                        lambda repo_key, issue_id: ("sc-qa", 0))
    monkeypatch.setattr(engine_select_mod, "get_scene_engine_selector",
                        lambda *a, **kw: {"tags": ["scope:global"]})

    def _boom(*a, **kw):
        raise RuntimeError("SRE scene has no bound engines (returns None upstream)")

    monkeypatch.setattr(engine_select_mod, "get_scene_pool_engine_ids", _boom)
    ids, sel, _scene, _uid, auth = events_route._redispatch_pool_columns(OLD_ID_MODE)
    assert auth is True, "selector 模式不应因 id 池读取失败而回落快照/报全离线"
    assert ids == ""
    assert json.loads(sel) == {"tags": ["scope:global"]}



def test_selector_zero_hit_returns_reason_on_empty_pool(env):
    reason = events_route._redispatch_selector_zero_hit(
        json.dumps({"tags": ["engine:no-such", "scope:global"]}), "sre",
        repo_key="gitcode:x/y", user_id=0)
    assert reason, "零命中必须返回人话原因（否则任务会 queued 挂到 120s 降级）"
    assert "无引擎满足标签" in reason or "不在线" in reason


def test_selector_zero_hit_silent_for_non_selector_inputs(env):
    for value in ("", "{}", "not-json", json.dumps({"tags": []}), None, {"tags": []}):
        assert events_route._redispatch_selector_zero_hit(
            value, "qa", repo_key="gitcode:x/y") == "", f"{value!r} 不应判成零命中"
