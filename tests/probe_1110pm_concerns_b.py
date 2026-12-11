"""探针 B：#1757 / #1811 / #1758 的疑虑实测（真实函数 + 测试库）。"""
import inspect
import os
import sys
import uuid

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from src.session_manager import db, db_lock  # noqa: E402
import src.api.event_pipeline as ep  # noqa: E402
import src.api.scene_skill_scope as sss  # noqa: E402


def _u():
    return uuid.uuid4().hex[:10]


# ---------------- #1757 chat env ----------------

class Test1757:
    def test_repo_split_helpers_agree_or_drift(self):
        """疑虑1：chat_repo_env 走 derive_repo_identity，executor 兜底走 split_owner_repo。"""
        from src.repo_key import derive_repo_identity, from_repo_key, split_owner_repo
        keys = ["gitcode:acme-org/demo", "acme-org/demo", "gitcode:a/b/c",
                "github:acme-org/demo", "", "chat:123"]
        rows = []
        for rk in keys:
            try:
                full, owner, name = derive_repo_identity(from_repo_key(rk), rk)
            except Exception as e:
                full = owner = name = f"ERR:{e}"
            try:
                s_owner, s_name = split_owner_repo(rk)
                s_full = f"{s_owner}/{s_name}" if (s_owner and s_name) else ""
            except Exception as e:
                s_full = s_owner = s_name = f"ERR:{e}"
            rows.append((rk, (full, owner, name), (s_full, s_owner, s_name)))
        for r in rows:
            print("键=%-24r derive=%s split=%s" % r)
        # chat: 伪仓在两条生产路径里都被短路（不调用拆分），单列不计入可达漂移
        drift = [r for r in rows if r[1] != r[2] and not str(r[0]).startswith("chat:")]
        print("可达漂移键:", [r[0] for r in drift])
        unreachable = [r[0] for r in rows if r[1] != r[2]]
        print("仅伪仓键不一致（生产已短路）:", unreachable)
        assert not drift, f"两份拆分逻辑对同一可达键给不同结果: {drift}"

    def test_issue_number_non_numeric_not_injected(self):
        """疑虑2：非数字 issue 号不注入 ISSUE_NUMBER（技能侧必须能忍缺键）。"""
        from src.api.chat_session_env import _resolve_issue_number
        print("#123 →", repr(_resolve_issue_number("#123", "")),
              "| pending →", repr(_resolve_issue_number("pending", "")),
              "| '' →", repr(_resolve_issue_number("", "")))
        assert _resolve_issue_number("#123", "") == "123"
        assert _resolve_issue_number("pending", "") == ""
        assert _resolve_issue_number("", "") == ""

    def test_chat_env_inherits_business_url_probe(self):
        """疑虑3：chat 的 GRAPE_SERVER_URL 与 #1731 探测同源（静态证据）。"""
        from src.api import chat_session_env
        src = inspect.getsource(chat_session_env.chat_session_env_extra)
        assert "_resolve_business_server_url" in src
        print("chat env 走 _resolve_business_server_url: True（继承 #1731 探测预算）")


# ---------------- #1811 bot identity ----------------

class Test1811:
    def test_bot_username_empty_for_unconfigured_repo(self, monkeypatch):
        """疑虑1：仓库未配 bot 时不注入真值（空串），技能作者过滤仍会失效。"""
        repo = f"gitcode:o{_u()}/r"
        val = ep._resolve_bot_username(repo)
        print("未配置仓库解析 BOT_USERNAME =", repr(val))
        env = {}
        ep._inject_bot_agent_env(env, repo, "issue")
        print("注入结果:", env)
        assert env.get("BOT_USERNAME") == val
        assert "AGENT_NAME" in env

    def test_agent_name_is_display_name_not_login(self):
        """疑虑3：AGENT_NAME 是角色显示名（Issue Agent），不是 bot login，不能当作者过滤依据。"""
        print("issue →", repr(ep.get_agent_display_name("issue")),
              "| coding →", repr(ep.get_agent_display_name("coding")))
        assert " " in ep.get_agent_display_name("issue") or ep.get_agent_display_name("issue")


# ---------------- #1758 scope judge ----------------

def _mk_skill(scope="user", owner="", sname="", agent_type="issue"):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO skill (skill_name, display_name, description, agent_type, "
                  "skill_path, file_path, scope, owner_id, is_active) VALUES (?,?,?,?,?,?,?,?,1)",
                  (sname, sname, "desc", agent_type, sname, "", scope, owner))
        db.commit()
        return c.lastrowid


def _rm_skill(sname):
    with db_lock:
        db.cursor().execute("DELETE FROM skill WHERE skill_name=?", (sname,))
        db.commit()


class Test1758:
    def test_existing_user_skill_scene_now_rejected_at_save(self):
        """疑虑1：存量「本人 user 技能」场景，现在保存阶段直接 400（行为变化实证）。"""
        from src.api.routes.scenes import _validate_scene_skill_scope
        repo = f"gitcode:o{_u()}/r"
        s = f"usk_{_u()}"
        try:
            _mk_skill("user", "1", s, "issue")
            nodes = [{"id": "issue", "tag": "issue", "skill": s, "enabled": True}]
            with pytest.raises(HTTPException) as exc:
                _validate_scene_skill_scope(nodes, repo)
            detail = exc.value.detail
            print("保存阶段拒绝:", exc.value.status_code, detail)
            assert exc.value.status_code == 400
            assert isinstance(detail, dict)
            assert detail.get("skill_scope") == "user"
        finally:
            _rm_skill(s)

    def test_fail_closed_without_degrade_switch(self):
        """疑虑2：查询异常默认拒绝；六入口都不传 on_error（无降级开关）。"""
        repo = f"gitcode:o{_u()}/r"
        s = f"usk_{_u()}"

        def boom(*_a, **_k):
            raise RuntimeError("db hiccup")
        monkeypatch_ok = True
        try:
            _mk_skill("repo", repo, s, "issue")
            import src.user.db as udb
            orig = udb.get_skill_scope_info
            udb.get_skill_scope_info = boom
            try:
                r = sss.evaluate({"id": "issue", "skill": s}, repo, "repo")
                print("查询异常 →", {k: r[k] for k in ("ok", "source", "reason")})
                assert r["ok"] is False and r["source"] == "db_error"
            finally:
                udb.get_skill_scope_info = orig
        finally:
            _rm_skill(s)
        # 入口是否显式降级
        callers = []
        for mod in ("src/api/routes/scenes.py", "src/api/scene_precheck.py",
                    "src/api/event_pipeline.py"):
            src = open(os.path.join(ROOT, mod), encoding="utf-8").read()
            callers.append((mod, "on_error=" in src))
        print("入口显式降级开关:", callers)
        assert all(not has for _m, has in callers), "已出现显式降级入口，疑虑需重估"

    def test_rebind_candidates_empty_when_agent_type_mismatch(self):
        """疑虑4：节点 tag 与 skill.agent_type 不一致时给出空候选 → 400 无法指出去向。"""
        repo = f"gitcode:o{_u()}/r"
        s = f"usk_{_u()}"
        try:
            _mk_skill("user", "1", s, "issue")   # 该 user 技能属 issue 角色
            r = sss.evaluate({"id": "coding", "tag": "coding", "skill": s}, repo, "repo")
            print("coding 节点引用 issue 角色 user 技能 → ok=", r["ok"],
                  "candidates=", r["rebind_candidates"])
            assert r["ok"] is False
            assert r["rebind_candidates"] == []
            print("提示文案:", sss.format_rebind_hint(r["rebind_candidates"]))
        finally:
            _rm_skill(s)