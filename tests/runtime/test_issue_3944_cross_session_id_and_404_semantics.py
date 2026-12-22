"""Issue #3944：同一 Issue 跨 runtime 的 issue_id 互相 404——跨会话 id 恒定性、
data_scope 作用域标注与 status get 404/403 语义细分测试。

覆盖（对齐 Spec 验收标准）：
- 跨会话恒定性：同一 (repo_key, issue_number) 残留重复卡片行时，两个 tk_ 会话
  各自 issues detail 解析出**同一** issue_id（最小 id 口径，首次建档行为权威行）。
- resolve_issue_card_ids 三态：无行 / 唯一行 / 多行（重复暴露 duplicate_card_count）。
- issues status get 404 细分：reason=issue_id_not_found + suggestion（非裸 404）。
- issues status get 会话作用域：tk_ 绑定其它仓库 → 403 reason=session_scope_denied
  （与 404「id 不存在」可区分）。
- data_scope 作用域标注：detail / status get 200 出参含 data_domain/deployment_id
  （GRAPE_DATA_DOMAIN / GRAPE_DEPLOYMENT_ID 环境变量口径）；VCS 兜底分支同样携带。
"""
import os
import sys
import uuid
from unittest.mock import patch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

# Issue #3944：测试内固定作用域标识，避免受宿主机 GRAPE_HOSTNAME / server_base_url 影响
os.environ["GRAPE_DATA_DOMAIN"] = "test-domain-3944"
os.environ["GRAPE_DEPLOYMENT_ID"] = "test-deploy-3944"

from fastapi.testclient import TestClient
from src.api.main import app
from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.auth import grape_account_db

client = TestClient(app)

_uid = None
OWNER = "i3944_org"
REPO = "repo"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
OTHER_REPO_KEY = "gitcode:i3944_org/other-repo"


def _jwt_headers():
    from src.api.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import get_token_version
    return {"Authorization": f"Bearer {create_access_token(_uid['id'], _uid['username'], get_token_version(_uid['id']))}"}


def _session_headers(repo_key=REPO_KEY, agent_type="qa"):
    """两个「runtime 会话」= 两个独立 tk_ 会话 token（不同 session_key，可同仓库）。"""
    from src.api import auth_token
    tok = auth_token.issue_session_token(
        session_key=f"i3944-{uuid.uuid4().hex}", repo_key=repo_key, agent_type=agent_type,
        user_id=(_uid["id"] if _uid else 0))
    return {"Authorization": f"Bearer {tok}"}


def _clean(number):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (REPO_KEY, number))
        c.execute("DELETE FROM events WHERE repo_key=? AND issue_id=?", (REPO_KEY, f"#{number}"))
        try:
            c.execute("DELETE FROM issue_state WHERE repo_key=? AND issue_id=?", (REPO_KEY, f"#{number}"))
        except Exception:
            pass
        db.commit()


def _insert_card(number, status="active", title="", repo_key=REPO_KEY):
    """直接落一行 issue 卡片（模拟历史建档），返回新行 id。"""
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status) "
            "VALUES (?, 'i3944_user', ?, ?, ?, ?)",
            (_uid["id"] if _uid else 0, repo_key, number, title or f"Issue #{number}", status))
        db.commit()
        return c.lastrowid


def setup_module():
    global _uid
    from src.api.db_setup import init_database
    init_database()
    _uid = grape_account_db.create_grape_account("i3944_user", email=None, password="pw123")
    if not _uid:
        _uid = grape_account_db.get_grape_account_by_username("i3944_user")
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        # Issue #5413：detail 入口校验仓库已托管；测试仓先登记为已托管
        c.execute("INSERT OR REPLACE INTO managed_repos "
                  "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
                  (REPO_KEY, OWNER, REPO, f"{OWNER}/{REPO}"))
        db.commit()


def teardown_module():
    if _uid:
        grape_account_db.soft_delete_account(_uid["id"])
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        db.commit()


# ===================== resolve_issue_card_ids 三态（稳定选取口径） =====================

class TestResolveIssueCardIds:
    def test_no_row_returns_none(self):
        from src.domains.runtime.issues_center import resolve_issue_card_ids
        _clean(9101)
        out = resolve_issue_card_ids(REPO_KEY, 9101)
        assert out["issue_id"] is None
        assert out["duplicate_card_count"] == 0
        assert out["duplicate_card_ids"] == []

    def test_single_row_returns_id(self):
        from src.domains.runtime.issues_center import resolve_issue_card_ids
        _clean(9102)
        cid = _insert_card(9102)
        out = resolve_issue_card_ids(REPO_KEY, 9102)
        assert out["issue_id"] == cid
        assert out["duplicate_card_count"] == 0

    def test_duplicate_rows_pick_min_id_and_expose(self):
        """重复行（模拟 2026-10-06 幂等修复前残留）：最小 id = 权威行，重复数暴露。

        生产唯一索引（idx_tasks_repo_issue）在位时重复行已被启动去重收敛——本用例
        临时摘索引注入历史形态，验证读侧口径不依赖索引也在位。
        """
        from src.domains.runtime.issues_center import resolve_issue_card_ids
        _clean(9103)
        _drop_issue_unique_index_if_exists()
        try:
            id_a = _insert_card(9103)
            id_b = _insert_card(9103)
            id_c = _insert_card(9103)
            out = resolve_issue_card_ids(REPO_KEY, 9103)
            assert out["issue_id"] == min(id_a, id_b, id_c)
            # 统一语义：count = 除权威行外的重复行数；ids 仅重复行（不含权威行）
            assert out["duplicate_card_count"] == 2
            assert out["duplicate_card_count"] == len(out["duplicate_card_ids"])
            assert sorted(out["duplicate_card_ids"]) == sorted([id_b, id_c])
            assert min(id_a, id_b, id_c) not in out["duplicate_card_ids"]
        finally:
            _clean(9103)
            _restore_issue_unique_index()


# ===================== 跨会话 issue_id 恒定性（issues detail） =====================

def _drop_issue_unique_index_if_exists():
    """测试脚手架：临时摘掉 (repo_key, issue_number) 唯一索引，注入历史重复行。

    生产库该索引（idx_tasks_repo_issue）自 2026-10-06 起已 UNIQUE 且启动时自动
    去重收敛——重复行只在「两套独立部署/数据域」间出现（本 Issue 的真实形态：
    runtime A/B 各自库各一行，5228/18827 互不可见）。单库测试用例需模拟该历史
    场景，验证读侧 ORDER BY id 口径在重复行存在时依然稳定（防御纵深：索引被
    破坏/迁移期的兜底）。结束后恢复索引。
    """
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DROP INDEX idx_tasks_repo_issue")
            db.commit()
        except Exception:
            pass


def _restore_issue_unique_index():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_repo_issue "
                      "ON issue(repo_key, issue_number)")
            db.commit()
        except Exception:
            db.rollback()


class TestCrossSessionIdStability:
    def test_two_sessions_resolve_same_issue_id_on_duplicate_rows(self):
        """两个 tk_ 会话对同一 Issue 的 detail 返回同一 issue_id（重复行场景）。

        复现原症状的域内形态：runtime A/B 两套注入各解析到不同卡片 → 本断言在
        ORDER BY id 口径下恒为最小 id 行，两会话一致。
        """
        _clean(9201)
        _drop_issue_unique_index_if_exists()
        try:
            _first = _insert_card(9201)
            _second = _insert_card(9201)  # 历史残留重复行（唯一索引被临时摘除）
            r1 = client.get(f"/api/issues/{OWNER}/{REPO}/9201", headers=_session_headers())
            r2 = client.get(f"/api/issues/{OWNER}/{REPO}/9201", headers=_session_headers())
            assert r1.status_code == 200, r1.text
            assert r2.status_code == 200, r2.text
            d1, d2 = r1.json(), r2.json()
            assert d1["issue_id"] == d2["issue_id"], "两会话必须解析同一内部卡片 id"
            assert d1["issue_id"] == min(_first, _second)
        finally:
            _clean(9201)
            _restore_issue_unique_index()

    def test_single_row_sessions_stable(self):
        _clean(9202)
        cid = _insert_card(9202)
        r1 = client.get(f"/api/issues/{OWNER}/{REPO}/9202", headers=_session_headers())
        r2 = client.get(f"/api/issues/{OWNER}/{REPO}/9202", headers=_session_headers())
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.json()["issue_id"] == cid == r2.json()["issue_id"]

    def test_public_sql_issue_id_by_repo_number_ordered(self):
        """mgmt 域读通道（issue_id_by_repo_number）与 runtime 同口径：最小 id。"""
        from src.domains.runtime import public as rt_public
        _clean(9203)
        _drop_issue_unique_index_if_exists()
        try:
            _a = _insert_card(9203)
            _b = _insert_card(9203)
            got = rt_public.read_one_any("issue_id_by_repo_number", (REPO_KEY, 9203))
            assert got and got[0] == min(_a, _b)
        finally:
            _clean(9203)
            _restore_issue_unique_index()

    def test_public_sql_issue_id_dual_stack_single_source(self):
        """QA Standards#2（#3944 复审）：issue_id_by_repo_number 的 %s/? 双栈 SQL 共享单源常量。

        防两份文本漂移（ORDER BY 口径此前靠注释约定同步、无守卫）：占位符外文本必须逐字一致。
        """
        from src.domains.runtime import public as rt_public
        _s = rt_public._READ_QUERIES["issue_id_by_repo_number"]
        _q = rt_public._ANY_QUERIES["issue_id_by_repo_number"]
        assert _s.replace("%s", "?") == _q
        assert "ORDER BY id" in _q

    def test_all_read_points_pick_min_id(self):
        """QA Spec#2（#3944 复审）：稳定解析闭环——event_pipeline 与 tasks.py 读点
        均复用 ORDER BY id 最小 id 口径（无 ORDER BY / DESC 残留）。"""
        from src.domains.runtime.pipeline.event_pipeline import resolve_issue_card_id
        from src.domains.runtime.routes.tasks import _resolve_issue_task_id
        _clean(9204)
        _drop_issue_unique_index_if_exists()
        try:
            id_a = _insert_card(9204)
            id_b = _insert_card(9204)
            _min = min(id_a, id_b)
            assert resolve_issue_card_id(REPO_KEY, 9204) == str(_min)
            assert _resolve_issue_task_id(REPO_KEY, 9204) == _min
        finally:
            _clean(9204)
            _restore_issue_unique_index()


# ===================== status get 404 语义细分 + 会话作用域 403 =====================

class TestStatusGetSemantics:
    def test_404_reason_issue_id_not_found(self):
        """id 不存在 → 结构化 404（reason + suggestion），非裸 404。"""
        with db_lock:
            missing = (db.cursor().execute("SELECT MAX(id) FROM issue").fetchone() or [0])[0] + 999999
        r = client.get(f"/api/issues/{missing}/status", headers=_session_headers())
        assert r.status_code == 404
        det = r.json()["detail"]
        assert det["code"] == 404
        assert det["reason"] == "issue_id_not_found"
        assert "suggestion" in det
        assert "数据域" in det["suggestion"] or "detail" in det["suggestion"]

    def test_404_back_compat_message_field(self):
        """向后兼容（Spec#4）：原 code/message 文案逐字保留 —— message 仍为「需求不存在」。"""
        with db_lock:
            missing = (db.cursor().execute("SELECT MAX(id) FROM issue").fetchone() or [0])[0] + 888888
        r = client.get(f"/api/issues/{missing}/status", headers=_session_headers())
        assert r.status_code == 404
        det = r.json()["detail"]
        assert det["code"] == 404
        assert det["message"] == "需求不存在"

    def test_other_repo_session_gets_403_session_scope_denied(self):
        """tk_ 会话访问不属其仓库的卡片 → 403 reason=session_scope_denied（与 404 可区分）。"""
        _clean(9301)
        cid = _insert_card(9301)
        other = _session_headers(repo_key=OTHER_REPO_KEY)
        r = client.get(f"/api/issues/{cid}/status", headers=other)
        assert r.status_code == 403
        det = r.json()["detail"]
        assert det["reason"] == "session_scope_denied"

    def test_403_message_no_repo_key_echo(self):
        """QA Spec#3（#3944 复审）：403 message 不回显行归属/会话绑定仓库明文。

        tk_ 可借回显的 repo_key 探测任意 id 的归属仓库（轻度信息暴露）——
        文案须与 detail 的 `_enforce_session_repo_scope` 同口径（资源措辞外不携带仓库标识）。
        """
        _clean(9303)
        cid = _insert_card(9303)
        other = _session_headers(repo_key=OTHER_REPO_KEY)
        r = client.get(f"/api/issues/{cid}/status", headers=other)
        assert r.status_code == 403
        det = r.json()["detail"]
        msg = det["message"]
        assert REPO_KEY not in msg, "403 message 不得回显行归属 repo_key"
        assert OTHER_REPO_KEY not in msg, "403 message 不得回显会话绑定 repo_key"
        assert "i3944_org" not in msg, "403 message 不得回显任何仓库标识"

    def test_404_detail_structured_issue_id_field(self):
        """QA Spec#2（#3944 复审）：404 detail 附结构化 issue_id 字段（可编程判定，非仅内嵌 message）。"""
        with db_lock:
            missing = (db.cursor().execute("SELECT MAX(id) FROM issue").fetchone() or [0])[0] + 777777
        r = client.get(f"/api/issues/{missing}/status", headers=_session_headers())
        assert r.status_code == 404
        det = r.json()["detail"]
        assert det["issue_id"] == str(missing)

    def test_own_repo_session_reads_status_with_data_scope(self):
        _clean(9302)
        cid = _insert_card(9302, status="processing")
        r = client.get(f"/api/issues/{cid}/status", headers=_session_headers())
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["id"] == cid
        assert d["repo_key"] == REPO_KEY
        assert d["issue_number"] == 9302
        # Issue #3944：作用域标注
        assert d["data_scope"]["data_domain"] == "test-domain-3944"
        assert d["data_scope"]["deployment_id"] == "test-deploy-3944"

    def test_bare_row_repo_key_normalized_to_candidates(self):
        """QA Spec#3（#3944 复审）：status get 作用域判定经 to_repo_key/repo_key_candidates
        归一——行 repo_key 为裸键（无平台前缀）时，带前缀的会话 token 仍放行（与 detail 同口径）。"""
        _clean(9304)
        cid = _insert_card(9304, repo_key=f"{OWNER}/{REPO}")  # 裸键 legacy 行
        r = client.get(f"/api/issues/{cid}/status", headers=_session_headers(repo_key=REPO_KEY))
        assert r.status_code == 200, r.text
        assert r.json()["id"] == cid


# ===================== detail data_scope 标注 =====================

class TestDetailDataScope:
    def test_detail_carries_data_scope(self):
        _clean(9401)
        _insert_card(9401)
        r = client.get(f"/api/issues/{OWNER}/{REPO}/9401", headers=_session_headers())
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["data_scope"]["data_domain"] == "test-domain-3944"
        assert d["data_scope"]["deployment_id"] == "test-deploy-3944"

    def test_detail_exposes_duplicate_diagnostics(self):
        """QA Spec#1/Standards#3（#3944 复审）：duplicate 检测信号的生产暴露出口。

        detail 出参在重复行存在时附带 duplicate_card_count/ids——resolve_issue_card_ids
        由此获得生产读点（不再是 test-only seam），「重复记录可检测」对 API 调用方成立。
        """
        _clean(9403)
        _drop_issue_unique_index_if_exists()
        try:
            _a = _insert_card(9403)
            _b = _insert_card(9403)
            r = client.get(f"/api/issues/{OWNER}/{REPO}/9403", headers=_session_headers())
            assert r.status_code == 200, r.text
            d = r.json()
            assert d["issue_id"] == min(_a, _b)
            assert d["duplicate_card_count"] == 1
            assert d["duplicate_card_count"] == len(d["duplicate_card_ids"])
            assert sorted(d["duplicate_card_ids"]) == [_b]
            assert _a not in d["duplicate_card_ids"]
        finally:
            _clean(9403)
            _restore_issue_unique_index()

    def test_detail_no_duplicate_fields_on_unique_row(self):
        """唯一行（生产常态）：不输出 duplicate 字段（零噪声，出参向后兼容）。"""
        _clean(9404)
        cid = _insert_card(9404)
        r = client.get(f"/api/issues/{OWNER}/{REPO}/9404", headers=_session_headers())
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["issue_id"] == cid
        assert "duplicate_card_count" not in d
        assert "duplicate_card_ids" not in d

    def test_detail_vcs_fallback_carries_data_scope(self):
        """兜底补建路径（VCS 核实存在 → 自动补建内部行）出参同样带 data_scope。

        测试环境无 VCS bot token，`_vcs_issue_lookup`（#672 双路径之一）恒 None，
        detail 走 #667 `_sync_missing_issue_row` 补建路径（patch fetch_issue_via_vcs
        模拟「VCS 侧存在」）——补建成功回读聚合时须同时携带 synced_by_fallback 与
        data_scope。source=vcs 纯透传分支（有 token 的生产路径）出参在同一 return
        字典，data_scope 由同一改动覆盖，不重复建桩。
        """
        _clean(9402)
        from src.api import event_pipeline as ep_mod
        with patch.object(ep_mod, "fetch_issue_via_vcs",
                          return_value=("exists", {"title": "VCS 兜底 3944", "user": {"login": "u"}})):
            r1 = client.get(f"/api/issues/{OWNER}/{REPO}/9402", headers=_jwt_headers())
            assert r1.status_code == 200, r1.text
            d1 = r1.json()
            assert d1.get("synced_by_fallback") is True
            assert d1["data_scope"]["data_domain"] == "test-domain-3944"
            assert d1["data_scope"]["deployment_id"] == "test-deploy-3944"
            r2 = client.get(f"/api/issues/{OWNER}/{REPO}/9402", headers=_jwt_headers())
            assert r2.status_code == 200, r2.text
            d2 = r2.json()
            # 补建后的常规内部行路径（不再带 synced_by_fallback）同样带 data_scope
            assert "synced_by_fallback" not in d2
            assert d2["data_scope"]["data_domain"] == "test-domain-3944"

    def test_detail_vcs_passthrough_branch_carries_data_scope(self):
        """QA Spec#5（#3944 复审）：VCS 纯透传分支（source=vcs，内部无卡片行）出参同样带
        data_scope——桩 `_vcs_issue_lookup` 命中，独立校验（不再只靠「同一 return 字典」约定）。"""
        _clean(9405)
        from src.domains.runtime.routes import issues as issues_mod
        _vcs = {"provider": "gitcode",
                "issue": {"title": "VCS pure 3944", "user": {"login": "u"}, "state": "open"}}
        with patch.object(issues_mod, "_vcs_issue_lookup", return_value=_vcs):
            r = client.get(f"/api/issues/{OWNER}/{REPO}/9405", headers=_jwt_headers())
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["source"] == "vcs"
        assert d["data_scope"]["data_domain"] == "test-domain-3944"
        assert d["data_scope"]["deployment_id"] == "test-deploy-3944"
