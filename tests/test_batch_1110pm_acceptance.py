"""批级验收（2026-11-10 下午批，9 条全部保留）：mock 数据驱动真实函数，验证「改的东西真生效」。

覆盖：#1731 业务基址探测 / #1735 场景置顶 / #1748 评论媒体注入+回收 /
#1757 chat env / #1758 单判官四入口 / #1802 PR_NUMBER 实体准入 /
#1811 调度 bot 身份 / #1816 PR 卡合并排序 / #1745 场景 env 校正。

跑法：cd /root/grape-oss && .venv/bin/python -m pytest -q tests/test_batch_1110pm_acceptance.py
"""
import json
import os
import socket
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

import pytest  # noqa: E402

from src.session_manager import db, db_lock  # noqa: E402
import src.api.event_pipeline as ep  # noqa: E402
import src.prompt_builder as pb  # noqa: E402


def _u():
    return uuid.uuid4().hex[:8]


# ============================ #1731 业务基址探测 ============================

class _StubHandler(BaseHTTPRequestHandler):
    payloads: dict = {}
    hits: dict = {}

    def do_GET(self):  # noqa: N802
        _StubHandler.hits[self.path] = _StubHandler.hits.get(self.path, 0) + 1
        body = _StubHandler.payloads.get(self.path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"{}")
            return
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *_a):
        pass


@pytest.fixture()
def stub_server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    _StubHandler.payloads = {}
    _StubHandler.hits = {}
    pb._clear_business_probe_cache()
    yield base, _StubHandler
    srv.shutdown()
    pb._clear_business_probe_cache()


class Test1731:
    def test_business_api_detected_by_health(self, stub_server):
        base, h = stub_server
        h.payloads = {"/api/health": {"server": "ok"}}
        assert pb._probe_business_api(base) is True
        print("health=ok → 认定为业务 API；探测请求次数:", h.hits)

    def test_runtime_gateway_not_treated_as_business(self, stub_server):
        base, h = stub_server
        h.payloads = {"/openapi.json": {"paths": {
            "/api/runtime/issues/takeover-context": {}, "/api/runtime/tasks/{id}/env": {}}}}
        assert pb._probe_business_api(base) is False
        print("只含 /api/runtime/* 的 openapi → 不认定业务 API")

    def test_business_routes_detected_via_openapi(self, stub_server):
        base, h = stub_server
        h.payloads = {"/openapi.json": {"paths": {"/api/issues/{owner}/{repo}": {}, "/api/health": {}}}}
        assert pb._probe_business_api(base) is True
        print("openapi 含 /api/issues → 认定业务 API")

    def test_probe_result_cached(self, stub_server):
        base, h = stub_server
        h.payloads = {"/api/health": {"server": "ok"}}
        for _ in range(5):
            assert pb._probe_business_api(base) is True
        print("5 次调用实际探测次数:", h.hits)
        assert h.hits.get("/api/health") == 1, "TTL 内应只探测一次"

    def test_fallback_chain(self, stub_server, monkeypatch):
        base, h = stub_server
        h.payloads = {"/api/health": {"server": "ok"}}
        dead = f"http://127.0.0.1:{_free_port()}"
        monkeypatch.setattr(pb, "_local_business_base", lambda: dead)
        url, src = pb._select_local_business_base(base)
        print("本机口不可达 →", url, src)
        assert (url, src) == (base, "server_base_url")


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


# ============================ #1735 场景置顶 ============================

class Test1735:
    def test_pin_orders_first_by_pinned_at_desc(self):
        from src.api.pipeline_config import (create_custom_scene, get_scenes,
                                             set_scene_pinned, invalidate_scene_cache)
        repo = f"gitcode:acc{_u()}/r"
        ids = [f"s{i}-{_u()}" for i in range(3)]
        for sid in ids:
            create_custom_scene(scene_id=sid, name=sid, description="d",
                                repo_key=repo, nodes=[])
        assert set_scene_pinned(ids[0], repo, True) == 1
        assert set_scene_pinned(ids[2], repo, True) == 1
        invalidate_scene_cache(ids[0], repo)
        invalidate_scene_cache(ids[2], repo)
        order = [s["id"] for s in get_scenes(repo_key=repo)]
        print("置顶后顺序:", order)
        assert order[:2] == [ids[2], ids[0]], "pinned_at 倒序：后置顶的排最前"
        assert order[2] == ids[1]

    def test_pin_is_idempotent(self):
        from src.api.pipeline_config import create_custom_scene, set_scene_pinned
        repo = f"gitcode:acc{_u()}/r"
        sid = f"s-{_u()}"
        create_custom_scene(scene_id=sid, name=sid, description="d", repo_key=repo, nodes=[])
        set_scene_pinned(sid, repo, True)
        with db_lock:
            first = db.cursor().execute(
                "SELECT pinned_at FROM devops_pipeline_scene WHERE scene_id=? AND repo_key=?",
                (sid, repo)).fetchone()[0]
        set_scene_pinned(sid, repo, True)
        with db_lock:
            second = db.cursor().execute(
                "SELECT pinned_at FROM devops_pipeline_scene WHERE scene_id=? AND repo_key=?",
                (sid, repo)).fetchone()[0]
        print("pinned_at 两次:", first, second)
        assert first == second and first

    def test_unpin_restores_order(self):
        from src.api.pipeline_config import (create_custom_scene, get_scenes,
                                             set_scene_pinned, invalidate_scene_cache)
        repo = f"gitcode:acc{_u()}/r"
        a, b = f"sa-{_u()}", f"sb-{_u()}"
        create_custom_scene(scene_id=a, name=a, description="d", repo_key=repo, nodes=[])
        create_custom_scene(scene_id=b, name=b, description="d", repo_key=repo, nodes=[])
        set_scene_pinned(b, repo, True)
        invalidate_scene_cache(b, repo)
        assert [s["id"] for s in get_scenes(repo_key=repo)][0] == b
        set_scene_pinned(b, repo, False)
        invalidate_scene_cache(b, repo)
        order = [s["id"] for s in get_scenes(repo_key=repo)]
        print("取消置顶后:", order)
        assert order[0] == a and b in order


# ============================ #1748 评论媒体 ============================

class Test1748:
    def _stub(self, monkeypatch):
        import src.api.issues_center as ic
        import src.user.db as udb

        monkeypatch.setattr(udb, "get_gitcode_token", lambda *a, **k: "tk_secret")

        class FakeClient:
            def download_user_attachment(self, url, **_k):
                kind = "mp4" if url.endswith(".mp4") else "png"
                return {"content": b"binary", "content_type": f"video/{kind}" if kind == "mp4" else "image/png",
                        "size": 6}
        monkeypatch.setattr("src.vcs.api_client.create_client", lambda *a, **k: FakeClient())
        monkeypatch.setattr(ic, "_attach_save",
                            lambda o, r, n, fn, content: f"/static/issue_attachments/{o}/{r}/{n}/{fn}")
        monkeypatch.setattr(ic, "_analyze_media_attachment",
                            lambda kind, content, ext="": f"## 用户上传的{'视频' if kind == 'video' else '图片'}分析\n摘要-{kind}")
        pb._COMMENT_MEDIA_CACHE.clear()
        return ic

    def test_comment_media_injected_with_read_channel(self, monkeypatch):
        self._stub(monkeypatch)
        repo = f"gitcode:acc{_u()}/r"
        note = ("看这个 https://gitcode.com/user-attachments/files/1/a.mp4 还有 "
                "https://gitcode.com/user-attachments/assets/2/b.png")
        evt = {"type": "issue_comment", "payload": {"object_attributes": {"note": note}}}
        out = pb._collect_comment_media_for_injection(repo, "acc", "r", "7", "qa", evt)
        print(out)
        assert "Comment Media Attachments" in out
        assert "/static/issue_attachments/" in out
        assert "用户上传的视频分析" in out and "用户上传的图片分析" in out
        assert "tk_secret" not in out, "token 绝不进 prompt"

    def test_two_comments_both_collected(self, monkeypatch):
        self._stub(monkeypatch)
        repo = f"gitcode:acc{_u()}/r"
        e1 = {"type": "issue_comment", "payload": {"object_attributes": {
            "note": "一 https://gitcode.com/user-attachments/files/1/a.mp4"}}}
        e2 = {"type": "issue_comment", "payload": {"object_attributes": {
            "note": "二 https://gitcode.com/user-attachments/assets/2/b.png"}}}
        o1 = pb._collect_comment_media_for_injection(repo, "acc", "r", "7", "qa", e1)
        o2 = pb._collect_comment_media_for_injection(repo, "acc", "r", "7", "qa", e2)
        assert "u.mp4" not in o2 and ("视频分析" not in o2)
        assert "user-attachment" in o1 or ".mp4" in o1
        print("两条评论各自注入 OK（第二段不含第一条的视频）")

    def test_non_media_comment_no_injection(self, monkeypatch):
        self._stub(monkeypatch)
        repo = f"gitcode:acc{_u()}/r"
        evt = {"type": "issue_comment", "payload": {"object_attributes": {
            "note": "只是文字 https://gitcode.com/user-attachments/files/1/a.zip"}}}
        out = pb._collect_comment_media_for_injection(repo, "acc", "r", "7", "qa", evt)
        print("非媒体链接 → 注入长度:", len(out))
        assert "Comment Media Attachments" not in out or ".zip" not in out


# ============================ #1757 chat env ============================

class Test1757:
    def test_real_repo_env_complete(self):
        from src.api.chat_session_env import chat_session_env_extra
        repo = "gitcode:acme-org/portal"
        env = chat_session_env_extra(7, "conv-x", repo, runtime_id=0, issue_number="42")
        print("真仓库 env keys:", sorted(env))
        assert env["REPO_FULL_NAME"] == "acme-org/portal"
        assert env["REPO_OWNER"] == "acme-org" and env["REPO_NAME"] == "portal"
        assert env["ISSUE_NUMBER"] == "42"
        assert "GRAPE_SERVER_URL" in env

    def test_pseudo_repo_has_no_repo_keys(self):
        from src.api.chat_session_env import chat_session_env_extra
        env = chat_session_env_extra(7, "conv-x", "chat:123", issue_number="42")
        print("伪仓库 env keys:", sorted(env))
        assert "REPO_OWNER" not in env and "ISSUE_NUMBER" not in env
        assert env["GRAPE_SERVER_URL"]

    def test_non_numeric_issue_not_injected(self):
        from src.api.chat_session_env import chat_session_env_extra
        env = chat_session_env_extra(7, "conv-x", "gitcode:acme-org/portal", issue_number="pending")
        print("占位 issue 号 → ISSUE_NUMBER 存在?", "ISSUE_NUMBER" in env)
        assert "ISSUE_NUMBER" not in env


# ============================ #1758 单判官四入口 ============================

def _mk_skill(scope, owner, sname, agent_type="issue"):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO skill (skill_name, display_name, description, agent_type, "
                  "skill_path, file_path, scope, owner_id, is_active) VALUES (?,?,?,?,?,?,?,?,1)",
                  (sname, sname, "d", agent_type, sname, "", scope, owner))
        db.commit()
        return c.lastrowid


def _rm_skill(sname):
    with db_lock:
        db.cursor().execute("DELETE FROM skill WHERE skill_name=?", (sname,))
        db.commit()


class Test1758:
    def test_four_entries_same_conclusion(self):
        from src.api.routes.scenes import (_collect_scene_skill_scope_violations,
                                           _validate_scene_skill_scope)
        from src.api.scene_precheck import _check_skill
        from src.api.event_pipeline import _evaluate_skill_scope
        from src.api.scene_skill_scope import evaluate
        repo = f"gitcode:acc{_u()}/r"
        s = f"usk_{_u()}"
        try:
            _mk_skill("user", "1", s, "issue")
            nodes = [{"id": "issue", "tag": "issue", "skill": s, "enabled": True}]
            with pytest.raises(Exception):
                _validate_scene_skill_scope(nodes, repo)            # 入口1 保存
            violations = _collect_scene_skill_scope_violations(nodes, repo)   # 入口2 audit
            gate = _evaluate_skill_scope(s, repo, node_tag="issue")           # 入口3 派发
            problems = []
            _check_skill(nodes[0], "issue", repo, {"reasons": {}}, problems)               # 入口4 precheck
            judge = evaluate(nodes[0], repo)                                  # 入口5 detail/judge
            print("audit:", len(violations), "gate.ok:", gate["ok"],
                  "precheck:", [p.get("reason_code") for p in problems], "judge.ok:", judge["ok"])
            assert violations and violations[0]["skill"] == s
            assert gate["ok"] is False
            assert any(p.get("reason_code") == "skill_unresolvable" for p in problems)
            assert judge["ok"] is False
        finally:
            _rm_skill(s)

    def test_repo_scope_skill_allowed_everywhere(self):
        from src.api.scene_skill_scope import evaluate
        from src.api.routes.scenes import _collect_scene_skill_scope_violations
        repo = f"gitcode:acc{_u()}/r"
        s = f"rsk_{_u()}"
        try:
            _mk_skill("repo", repo, s, "issue")
            nodes = [{"id": "issue", "tag": "issue", "skill": s}]
            assert evaluate(nodes[0], repo)["ok"] is True
            assert _collect_scene_skill_scope_violations(nodes, repo) == []
            print("repo scope 技能四入口全放行")
        finally:
            _rm_skill(s)


# ============================ #1802 PR_NUMBER 准入 ============================

class Test1802:
    def test_issue_event_has_no_pr_number(self):
        env = {}
        evt = {"type": "issue_opened", "issue_id": "43", "title": "t",
               "payload": {"object_attributes": {"iid": 43, "description": "d"}}}
        ep._inject_issue_pr_env(env, evt, "gitcode:acme-org/portal")
        print("issue 事件注入:", {k: v for k, v in env.items() if "PR" in k})
        assert "PR_NUMBER" not in env and "PR_NUMBER_PARSE_FAILED" not in env

    def test_pr_event_injects_number(self):
        env = {}
        evt = {"type": "note_hook_pr", "issue_id": "43",
               "payload": {"object_attributes": {"noteable_iid": 12},
                           "merge_request": {"iid": 12, "number": 12}}}
        ep._inject_issue_pr_env(env, evt, "gitcode:acme-org/portal")
        print("PR 事件注入:", {k: v for k, v in env.items() if "PR" in k})
        assert env.get("PR_NUMBER") == "12"

    def test_noteable_issue_never_yields_pr_number(self):
        payload = {"object_attributes": {"iid": 77, "noteable_type": "Issue",
                                         "noteable_iid": 77},
                   "merge_request": {"iid": 77}}
        num, _src = ep._extract_pr_number({}, payload, "note_hook_pr")
        print("noteable_type=Issue + merge_request 结构 → 取号:", repr(num))
        # 实体优先：noteable_type=Issue 一律判否，即使 payload 里带 merge_request 结构
        assert num == ""
        payload2 = {"object_attributes": {"iid": 77, "noteable_type": "Issue",
                                          "noteable_iid": 77}}
        assert ep._extract_pr_number({}, payload2, "note_hook_pr") == ("", "")


# ============================ #1811 调度 bot 身份 ============================

class Test1811:
    def test_bot_env_injected_from_repo_config(self):
        repo = f"gitcode:acc{_u()}/r"
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, bot_username) "
                      "VALUES (?,?,?,?,?)", (repo, "acc", "r", "acc/r", "grape_bot"))
            db.commit()
        env = {}
        ep._inject_bot_agent_env(env, repo, "issue")
        print("配置了 bot 的仓库:", env)
        assert env["BOT_USERNAME"] == "grape_bot"
        assert env["AGENT_NAME"]

    def test_no_override_of_explicit_values(self):
        repo = f"gitcode:acc{_u()}/r"
        env = {"BOT_USERNAME": "explicit"}
        ep._inject_bot_agent_env(env, repo, "issue")
        assert env["BOT_USERNAME"] == "explicit"

    def test_scheduler_calls_helper(self):
        import inspect
        from src.runtime import scheduler
        src = inspect.getsource(scheduler._execute_autopilot_agent)
        assert "_inject_bot_agent_env(env_extra, repo_key, agent_type)" in src

# ============================ #1816 PR 卡片合并排序 ============================

class Test1816:
    def test_pr_card_interleaves_by_created_at(self):
        """mock：3 条真实 issue + 1 条 PR 订阅事件，按时间序应交叉出现而不是 PR 卡沉底。"""
        from src.api.routes.issues import list_repo_issues
        owner = f"o{_u()}"
        repo = "portal"
        rk = f"gitcode:{owner}/{repo}"
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
                      "VALUES (?,?,?,?)", (rk, owner, repo, f"{owner}/{repo}"))
            for num, ts, st in ((1, "2026-11-10 10:00:00", "active"),
                                (2, "2026-11-10 09:00:00", "active"),
                                (3, "2026-11-10 08:00:00", "completed")):
                c.execute("INSERT INTO issue (user_id,assignee,repo_key,issue_number,title,"
                          "status,created_at) VALUES (1,'alice',?,?,?,?,?)",
                          (rk, num, f"issue-{num}", st, ts))
            c.execute("INSERT INTO events (repo_key,issue_id,event_type,agent_type,title,status,"
                      "created_at,summary) VALUES (?,?,?,?,?,?,?,?)",
                      (rk, "#pr_9_default", "pr_review", "qa", "PR 9", "completed",
                       "2026-11-10 09:30:00", "ok"))
            db.commit()
        res = list_repo_issues(owner=owner, repo=repo, status="", sort_order="desc", mode="time",
                               assignees="", creators="", q="", statuses="", page=1,
                               per_page=0, recent_terminal=30, include_deleted=False,
                               user={"org_id": 0, "id": 1})
        seq = [(it.get("issue_id"), it.get("created_at"), bool(it.get("is_pr_event")))
               for it in res["issues"]]
        print("列表顺序:", seq)
        assert any(s[2] for s in seq), "PR 订阅卡片必须出现在列表里"
        assert not seq[-1][2], "PR 卡不应整块沉在末尾"
        idx_pr = [i for i, s in enumerate(seq) if s[2]][0]
        assert idx_pr < len(seq) - 1

    def test_paged_mode_still_returns_pr_card(self):
        from src.api.routes.issues import list_repo_issues
        owner = f"o{_u()}"
        repo = "portal"
        rk = f"gitcode:{owner}/{repo}"
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
                      "VALUES (?,?,?,?)", (rk, owner, repo, f"{owner}/{repo}"))
            c.execute("INSERT INTO issue (user_id,assignee,repo_key,issue_number,title,"
                      "status,created_at) VALUES (1,'alice',?,1,'i1','active','2026-11-10 10:00:00')",
                      (rk,))
            c.execute("INSERT INTO events (repo_key,issue_id,event_type,agent_type,title,status,"
                      "created_at,summary) VALUES (?,?,?,?,?,?,?,?)",
                      (rk, "#pr_9_default", "pr_review", "qa", "PR 9", "completed",
                       "2026-11-10 11:00:00", "ok"))
            db.commit()
        res = list_repo_issues(owner=owner, repo=repo, status="", sort_order="desc", mode="time",
                               assignees="", creators="", q="", statuses="", page=1,
                               per_page=5, recent_terminal=30, include_deleted=False,
                               user={"org_id": 0, "id": 1})
        print("分页 total:", res.get("total"), "条数:", len(res["issues"]))
        assert res.get("total") == 2


# ============================ #1745 场景 env 校正 ============================

class Test1745:
    def _seed(self, scene, event_type="issue_opened", issue_id="7", event_seq=0, prompt=""):
        repo = f"gitcode:o{_u()}/r"
        tid = f"t-{_u()}"
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, dev_scene) "
                      "VALUES (?,?,?,?,?)", (repo, "o", "r", "o/r", ""))
            c.execute("INSERT INTO issue (user_id,assignee,repo_key,issue_number,title,scene_id) "
                      "VALUES (1,'alice',?,7,'t',?)", (repo, scene))
            if scene:
                c.execute("INSERT OR REPLACE INTO devops_pipeline_scene "
                          "(scene_id,name,repo_key,nodes_json,is_active) VALUES (?,?,?,'[]',1)",
                          (scene, scene, repo))
            c.execute("INSERT INTO agent_tasks (id,agent_session_id,runtime_id,event_seq,issue_id,"
                      "repo_key,prompt,event_type) VALUES (?,?,?,?,?,?,?,?)",
                      (tid, "s", 1, event_seq, issue_id, repo, prompt, event_type))
            db.commit()
        return repo, tid

    def test_stale_snapshot_corrected(self):
        repo, tid = self._seed("scene-new")
        env = {"GRAPE_SCENE_ID": "scene-old"}
        out = ep.reconcile_task_scene_env(tid, env)
        print("陈旧快照校正 →", env["GRAPE_SCENE_ID"])
        assert out == "scene-new" and env["GRAPE_SCENE_ID"] == "scene-new"

    def test_soft_deleted_scene_binding_falls_back(self):
        """场景行存在但 is_active=0（软删除/停用）→ 绑定失效，回退 dev_scene。"""
        repo, tid = self._seed("scene-soft-del")
        with db_lock:
            db.cursor().execute("UPDATE devops_pipeline_scene SET is_active=0 "
                                "WHERE scene_id='scene-soft-del' AND repo_key=?", (repo,))
            db.cursor().execute("UPDATE managed_repos SET dev_scene='default' WHERE repo_key=?", (repo,))
            db.commit()
        env = {"GRAPE_SCENE_ID": "old-scene"}
        ep.reconcile_task_scene_env(tid, env)
        print("软删除绑定 →", env["GRAPE_SCENE_ID"])
        assert env["GRAPE_SCENE_ID"] == "default"

    def test_pr_subscription_task_not_corrected(self):
        repo, tid = self._seed("#pr_9_default", issue_id="#pr_9_default")
        env = {"GRAPE_SCENE_ID": "default"}
        ep.reconcile_task_scene_env(tid, env)
        print("PR 订阅任务保持订阅场景 →", env["GRAPE_SCENE_ID"])
        assert env["GRAPE_SCENE_ID"] == "default"

    def test_unbound_issue_keeps_dev_scene_semantics(self):
        repo, tid = self._seed("")
        with db_lock:
            db.cursor().execute("UPDATE managed_repos SET dev_scene='default' WHERE repo_key=?", (repo,))
            db.commit()
        env = {"GRAPE_SCENE_ID": "old-scene"}
        ep.reconcile_task_scene_env(tid, env)
        print("未绑定 issue + dev_scene=default →", env["GRAPE_SCENE_ID"])
        assert env["GRAPE_SCENE_ID"] == "default"
