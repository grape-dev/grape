"""批级验收（2026-11-11 16:19 增量 ea76c5911 → 9e4821728，6 组）：

    #1954 QA 检出基线对齐    #1948 A2A 反向打回门禁 + 排队不丢事件
    #1962 A2A 时间口径       #1963 QA 门禁误判 + pending_review 迁移
    #1961 看板搜索空态       #1942 force 提示与文档口径

原则：mock/真实临时仓驱动**真实函数**，不复制业务逻辑；每条断言对应台账
`~/.hermes/state/weekly-mys-review-20261111.md` 里的「验收阶段必查」编号。
"""
from __future__ import annotations

import os
import subprocess

import pytest

REPO = "gitcode:acme/demo-portal"
ISSUE = "77"
SCENE = "5001"


# ---------------------------------------------------------------- git 造数
def _git(args, cwd):
    return subprocess.run(
        ["git", "-c", "user.name=alice", "-c", "user.email=alice@example.com", *args],
        cwd=cwd, capture_output=True, text=True)


def _mkrepo(path):
    """造一个真实 git 仓：c1/main, c2，并把 origin/feat/issue-77 指向 c2。"""
    path.mkdir(parents=True, exist_ok=True)
    _git(["init", "-b", "main", "-q"], path)
    for name in ("a.txt", "b.txt"):
        (path / name).write_text(name)
        _git(["add", name], path)
        _git(["commit", "-q", "-m", f"add {name}"], path)
    c1 = _git(["rev-parse", "HEAD~1"], path).stdout.strip()
    c2 = _git(["rev-parse", "HEAD"], path).stdout.strip()
    _git(["update-ref", "refs/remotes/origin/feat/issue-77", c2], path)
    return path, c1, c2


# ---------------------------------------------------------------- #1954
class TestDeliveryBaseline1954:
    def test_priority_remote_branch_wins_over_explicit_sha(self, tmp_path):
        """必查③：origin/{branch} 在显式 delivery_sha 之前 → 复检老提交会被远端最新盖过。"""
        from src.runtime import repogit
        base, c1, c2 = _mkrepo(tmp_path / "base")
        sha, src_label = repogit.resolve_delivery_sha(
            str(base), "feat/issue-77", delivery_sha=c1)
        assert sha == c2, "应验：远端分支最新优先，显式 delivery_sha 被盖过"
        assert src_label == "origin/feat/issue-77"

    def test_fallback_to_explicit_sha_when_branch_missing(self, tmp_path):
        from src.runtime import repogit
        base, c1, _c2 = _mkrepo(tmp_path / "base")
        _git(["update-ref", "-d", "refs/remotes/origin/feat/issue-77"], base)
        sha, label = repogit.resolve_delivery_sha(str(base), "feat/issue-77", delivery_sha=c1)
        assert (sha, label) == (c1, "delivery_sha")

    def test_unresolved_returns_empty(self, tmp_path):
        from src.runtime import repogit
        base, _c1, _c2 = _mkrepo(tmp_path / "base")
        _git(["update-ref", "-d", "refs/remotes/origin/feat/issue-77"], base)
        assert repogit.resolve_delivery_sha(str(base), "feat/issue-77") == ("", "")

    def test_clean_worktree_aligns(self, tmp_path):
        from src.runtime import repogit
        base, c1, c2 = _mkrepo(tmp_path / "base")
        wt = tmp_path / "qa-wt"
        _git(["worktree", "add", "--detach", str(wt), c1], base)
        out = repogit.align_worktree_to_delivery(str(wt), c2)
        assert out["aligned"] is True and out["reason"] == "aligned"
        assert out["new_sha"] == c2

    def test_untracked_residue_skips_alignment_per_spec(self, tmp_path):
        """AC 口径（作者写死，本轮复核后不改）：未跟踪残留也判脏 → 不对齐。

        依据 spec/AC：「避免旧产物污染本次取证」。实测确认行为与 AC 一致。
        """
        from src.runtime import repogit
        base, c1, c2 = _mkrepo(tmp_path / "base")
        wt = tmp_path / "qa-wt"
        _git(["worktree", "add", "--detach", str(wt), c1], base)
        (wt / "last-run.log").write_text("leftover")
        out = repogit.align_worktree_to_delivery(str(wt), c2)
        assert out["aligned"] is False and out["reason"] == "dirty_skip"
        assert repogit.worktree_head_sha(str(wt)) == c1

    def test_tracked_modification_skips_alignment(self, tmp_path):
        """已跟踪文件有未提交修改 → 同样跳过（不覆盖检测方内容）。"""
        from src.runtime import repogit
        base, c1, c2 = _mkrepo(tmp_path / "base")
        wt = tmp_path / "qa-wt"
        _git(["worktree", "add", "--detach", str(wt), c1], base)
        (wt / "a.txt").write_text("edited by inspector")
        out = repogit.align_worktree_to_delivery(str(wt), c2)
        assert out["aligned"] is False and out["reason"] == "dirty_skip"
        assert repogit.worktree_head_sha(str(wt)) == c1

    def test_guard_passes_when_sha_missing(self, tmp_path):
        """必查④：对齐失败支（sha 缺失）就降级放行，闸无效。"""
        from src.runtime import repogit, worktree_guard
        base, c1, _c2 = _mkrepo(tmp_path / "base")
        wt = tmp_path / "qa-wt"
        _git(["worktree", "add", "--detach", str(wt), c1], base)
        res = worktree_guard.check_delivery_alignment(str(wt), "")
        assert res["ok"] is True and res["reason"] == "delivery_sha_missing"

    def test_guard_blocks_on_mismatch(self, tmp_path):
        from src.runtime import repogit, worktree_guard
        base, c1, c2 = _mkrepo(tmp_path / "base")
        wt = tmp_path / "qa-wt"
        _git(["worktree", "add", "--detach", str(wt), c1], base)
        res = worktree_guard.check_delivery_alignment(str(wt), c2)
        assert res["ok"] is False and res["reason"] == "baseline_mismatch"
        assert "基线不一致" in res["message"]

    def test_producer_candidates_are_git_agents_only(self, tmp_path, monkeypatch):
        """必查①复核结论（本轮修正）：只有 coding/qa/sre 建工作树。

        vod / issue 从不建 Issue 工作树 → 「固定顺序 coding→sre→vod」实际等价于
        coding→sre，报障场景的产出方只可能是 coding（或 sre）。断言这条事实，
        避免以后又把 vod 当候选而指到不存在的目录。
        """
        import src.config as cfg
        monkeypatch.setattr(cfg, "WORKSPACE_DIR", str(tmp_path), raising=False)
        from src.runtime import agent, repogit
        assert repogit.is_git_agent("coding") and repogit.is_git_agent("sre")
        assert not repogit.is_git_agent("vod") and not repogit.is_git_agent("issue")
        for a in ("coding", "sre", "qa"):
            os.makedirs(repogit.issue_dir_for(REPO, a, ISSUE), exist_ok=True)
        qa_dir = repogit.issue_dir_for(REPO, "qa", ISSUE)
        got = agent._resolve_producer_workspace({}, REPO, ISSUE, qa_dir)
        assert got == repogit.issue_dir_for(REPO, "coding", ISSUE), f"got={got}"

    def test_producer_workspace_explicit_env_honored(self, tmp_path, monkeypatch):
        import src.config as cfg
        monkeypatch.setattr(cfg, "WORKSPACE_DIR", str(tmp_path), raising=False)
        from src.runtime import agent, repogit
        vod = repogit.issue_dir_for(REPO, "vod", ISSUE)
        os.makedirs(vod, exist_ok=True)
        qa_dir = repogit.issue_dir_for(REPO, "qa", ISSUE)
        got = agent._resolve_producer_workspace(
            {"GRAPE_PRODUCER_WORKSPACE": vod}, REPO, ISSUE, qa_dir)
        assert got == vod


# ---------------------------------------------------------------- #1948 / #1962 造数
def _clean():
    from src.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM event_skipped WHERE repo_key=?", (REPO,))
        db.commit()


def _seed(agent, status="completed", offset=0, ctx="seed"):
    from src.api.event_store import append_event
    from src.api.time_utils import db_now_str
    from src.session_manager import db, db_lock
    seq = append_event(
        repo_key=REPO, event_type="a2a_event", title=f"A2A: {agent}",
        issue_id=f"#{ISSUE}", source="a2a", agent_type=agent,
        summary=f"A2A: → {agent}",
        payload={"issue_number": ISSUE, "context": ctx}, status=status)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET created_at=?, scene_id=? WHERE seq=?",
                  (db_now_str(-offset), SCENE, seq))
        db.commit()
    return seq


def _seed_skip(detail="target=coding", offset=0):
    from src.api.a2a_dispatch_guard import record_skip
    from src.api.time_utils import db_now_str
    from src.session_manager import db, db_lock
    record_skip(REPO, ISSUE, "coding", "duplicate_key:1", detail=detail)
    with db_lock:
        c = db.cursor()
        _id = c.execute("SELECT MAX(id) FROM event_skipped WHERE repo_key=?",
                        (REPO,)).fetchone()[0]
        c.execute("UPDATE event_skipped SET created_at=? WHERE id=?",
                  (db_now_str(-offset), _id))
        db.commit()


NODES = [{"id": "vod", "next": "issue"}, {"id": "issue", "next": "coding"},
         {"id": "coding", "next": "qa"}, {"id": "qa"}]


@pytest.fixture(autouse=True)
def _db_clean():
    _clean()
    yield
    _clean()


class TestReverseDispatch1948:
    def test_caller_self_excluded_releases_rework(self):
        """主路径：qa 自己 running 时打回 coding，排除自身后放行。"""
        from src.api.a2a_dispatch_guard import find_running_downstream
        qa_seq = _seed("qa", status="running")
        blocked = find_running_downstream(REPO, ISSUE, "coding", SCENE, NODES)
        assert blocked.get("seq") == qa_seq, "不排除自身时仍被自锁"
        free = find_running_downstream(REPO, ISSUE, "coding", SCENE, NODES,
                                       exclude_seq=qa_seq)
        assert free == {}

    def test_residual_same_agent_still_blocks(self):
        """必查②：只排除自己那一条 seq，同 agent 另一条 running 仍挡。"""
        from src.api.a2a_dispatch_guard import find_running_downstream
        first = _seed("qa", status="running")
        second = _seed("qa", status="running")
        assert first != second
        got = find_running_downstream(REPO, ISSUE, "coding", SCENE, NODES,
                                      exclude_seq=first)
        assert got.get("seq") == second, "应验：残留同 agent running 仍拦截"

    def test_queued_does_not_count_as_active(self):
        """queued 不进活跃判定，不会互相挡（#1948 新状态值）。"""
        from src.api.a2a_dispatch_guard import find_active_duplicate
        _seed("coding", status="queued")
        assert find_active_duplicate(REPO, ISSUE, "coding", SCENE,
                                     context_key="k2") == {}


class TestTimeWindow1962:
    def test_backend_semantics(self, monkeypatch):
        from src.api import a2a_dispatch_guard as guard

        from src.api import time_utils
        monkeypatch.setattr(time_utils, "_db_backend", lambda: "mysql")
        dt = guard._parse_ts("2026-11-11 10:09:37")
        assert dt.isoformat() == "2026-11-11T02:09:37+00:00"
        # sqlite：同一串维持 UTC 语义
        monkeypatch.setattr(time_utils, "_db_backend", lambda: "sqlite")
        dt2 = guard._parse_ts("2026-11-11 10:09:37")
        assert dt2.isoformat() == "2026-11-11T10:09:37+00:00"

    def test_window_120s_and_exclude(self):
        from src.api.a2a_dispatch_guard import find_window_duplicate
        recent = _seed("coding", status="completed", offset=60)
        assert find_window_duplicate(REPO, ISSUE, "coding", SCENE).get("seq") == recent
        assert find_window_duplicate(REPO, ISSUE, "coding", SCENE,
                                     exclude_seq=recent) == {}
        _seed("coding", status="completed", offset=7200)
        assert find_window_duplicate(REPO, ISSUE, "coding", SCENE,
                                     exclude_seq=recent) == {}, "2h 前已出窗"

    def test_storm_window_counts(self):
        from src.api.a2a_dispatch_guard import detect_dispatch_storm
        for off in (30, 240, 5400):
            _seed("coding", status="completed", offset=off)
        _seed_skip(offset=40)
        _seed_skip(offset=9000)
        w120 = detect_dispatch_storm(REPO, ISSUE, "coding", upcoming=0, window_seconds=120)
        w600 = detect_dispatch_storm(REPO, ISSUE, "coding", upcoming=0, window_seconds=600)
        assert w120["count"] == 2, f"120s 窗内应 2 条（事件+跳过），实测 {w120}"
        assert w600["count"] == 3, f"600s 窗内应 3 条，实测 {w600}"


# ---------------------------------------------------------------- #1963
class TestQaClassification1963:
    PASS_TEXTS = [
        "报告 QA 8/8 通过放行（13-20 全 PASS；LLM 叙事复核四项通过），报告指纹 3cae651dc48a",
        "09 号案例报告 QA 8/8 通过放行（13-20 全 PASS，LLM 复核叙事质量通过）",
        "均 8/8 PASS、处置=放行，无硬打回/无 A2A",
        "未发现任何阻塞项，全部通过",
        "无根本性问题，可以合入",
    ]
    FAIL_TEXTS = [
        "A1 FAIL 135 项（collect/原始案例.md 缺失）/ A2·A3·A4 PASS",
        "A1 未通过，需整改 3 项",
        "未全部驳回，仍有 2 项待整改",
        "13-20 中有 3 项驳回",
        "阻塞 2 项：collect 缺失",
        "critical: 2",
    ]

    def test_known_pass_texts(self):
        """通过类文本不得被判 fail；strict pass 数与 unknown 数分开记账。"""
        from src.api.qa_gate import classify_qa_conclusion
        bad = [t for t in self.PASS_TEXTS
               if classify_qa_conclusion("completed", t) == "fail"]
        assert not bad, f"误判：{bad}"
        verdicts = {t: classify_qa_conclusion("completed", t) for t in self.PASS_TEXTS}
        unknown = [t for t, v in verdicts.items() if v == "unknown"]
        # 「无根本性问题，可以合入」判 unknown（不阻断，但不显式放行）——记录，不打回
        assert len(unknown) <= 1, f"unknown 超出预期：{unknown}"

    def test_real_fail_texts_still_fail(self):
        """必查①（反向误放行）：真失败样本逐条喂真实判定函数。"""
        from src.api.qa_gate import classify_qa_conclusion
        bad = [t for t in self.FAIL_TEXTS
               if classify_qa_conclusion("completed", t) != "fail"]
        assert not bad, f"应验：以下真失败样本被判放行 → {bad}"

    def test_status_precedence(self):
        from src.api.qa_gate import classify_qa_conclusion
        assert classify_qa_conclusion("completed", "", {"next_step": "a2a_coding"}) == "fail"
        assert classify_qa_conclusion("running", "8/8 通过放行") == "unknown"
        assert classify_qa_conclusion("cancelled", "8/8 通过放行") == "fail"


# ---------------------------------------------------------------- #1942 / #1961 静态
class TestForceHintAndStatic1962_1961:
    def test_force_hint_mentions_both_places(self):
        from src.api.routes.webhook import _a2a_force_resend_hint
        txt = _a2a_force_resend_hint()
        assert "top level" in txt and "payload" in txt
        assert "force=true to dispatch immediately" in txt, "旧检索子串不能丢"
        assert "idempotency_key" in txt

    def test_i18n_key_present_both_langs(self):
        import json
        root = os.path.join(os.path.dirname(__file__), "..", "src", "api", "static")
        for lang in ("zh", "en"):
            with open(os.path.join(root, "locales", lang, "tasks.json"), encoding="utf-8") as f:
                assert json.load(f).get("searching"), f"{lang} 缺 tasks.searching"

    def test_static_version_bumped(self):
        """本轮补丁（0e2a6549d）：events.js v=65、i18n pin=40。"""
        root = os.path.join(os.path.dirname(__file__), "..", "src", "api", "static")
        with open(os.path.join(root, "index.html"), encoding="utf-8") as f:
            html = f.read()
        assert "pages/events.js?v=65" in html
        assert "__I18N_CACHE_VER__='40'" in html