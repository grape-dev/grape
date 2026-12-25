import sys, os, uuid
from unittest import mock

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from src.kernel.session_manager import db, db_lock
import src.api.feedback_issue_converter as conv


def _insert(source="agent", title="测试", skill_name="", skill_scope="",
            repo_key="gitcode:o/r", task_id="", is_deleted=0,
            issue_url="", description="desc", issue_id=None,
            agent_type="coding", fail_summary="sum", feedback_kind=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO user_feedback "
            "(user_id, username, category, title, description, repo_key, status, source, "
            "task_id, skill_id, skill_name, skill_scope, issue_url, issue_number, "
            "converted_at, is_deleted, agent_type, fail_summary, event_seq, issue_id, "
            "feedback_kind) "
            "VALUES (?,?,?,?,?,?,'open',?,?,?,?,?,?,?,NULL,?,?,?,?,?,?)",
            (0, "", "bug", title, description, repo_key, source,
             task_id, 0, skill_name, skill_scope, issue_url, "",
             is_deleted, agent_type, fail_summary, 0, issue_id, feedback_kind))
        db.commit()
        return c.lastrowid


def _cleanup(*fids):
    with db_lock:
        for f in fids:
            db.execute("DELETE FROM user_feedback WHERE id=?", (f,))
        db.commit()


class TestFeedbackIssueConverter:
    def test_idempotent_same_task_title(self):
        f1 = _insert(title="同题", task_id="t-1", skill_name="sk", skill_scope="official",
                     repo_key="gitcode:o/r")
        f2 = _insert(title="同题", task_id="t-1", skill_name="sk", skill_scope="official",
                     repo_key="gitcode:o/r")
        try:
            with mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 11, "url": "gitcode:issues/11"}) as m, \
                 mock.patch.object(conv, "_official_skills_target",
                                   return_value=("gitcode", "grape-dev", "grape-skills", "GB")):
                conv.convert_pending_feedback(limit=10)
            assert m.call_count == 1
            with db_lock:
                rows = db.execute(
                    "SELECT issue_url, issue_number FROM user_feedback WHERE id IN (?,?)",
                    (f1, f2)).fetchall()
            assert {r[0] for r in rows} == {"gitcode:issues/11"}
        finally:
            _cleanup(f1, f2)

    def test_official_skill_target_repo(self):
        fid = _insert(skill_name="grape-cli", skill_scope="official",
                      repo_key="gitcode:o/r", task_id="t-2")
        try:
            with mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 12, "url": "u"}) as m, \
                 mock.patch.object(conv, "_official_skills_target",
                                   return_value=("gitcode", "grape-dev", "grape-skills",
                                                 "GLOBAL_BOT")):
                conv.convert_pending_feedback(limit=10)
            assert m.called
            assert m.call_args[0][:4] == ("gitcode", "grape-dev", "grape-skills", "GLOBAL_BOT")
            with db_lock:
                row = db.execute("SELECT issue_url FROM user_feedback WHERE id=?",
                                 (fid,)).fetchone()
            assert row[0] == "u"
        finally:
            _cleanup(fid)

    def test_repo_skill_target_feedback_repo(self):
        fid = _insert(skill_name="repo-sk", skill_scope="repo",
                      repo_key="gitcode:o/r", task_id="t-3")
        try:
            with mock.patch.object(conv, "_repo_bot_token", return_value="REPO_BOT") as t, \
                 mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 13, "url": "u2"}) as m, \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")):
                conv.convert_pending_feedback(limit=10)
            assert m.called
            assert m.call_args[0][:4] == ("gitcode", "o", "r", "REPO_BOT")
        finally:
            _cleanup(fid)

    def test_success_writes_back(self):
        fid = _insert(skill_name="sk", skill_scope="repo", task_id="t-4",
                      repo_key="gitcode:o/r")
        try:
            with mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 14, "url": "u3"}) as m, \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")):
                conv.convert_pending_feedback(limit=10)
            with db_lock:
                row = db.execute(
                    "SELECT issue_url, issue_number, converted_at FROM user_feedback WHERE id=?",
                    (fid,)).fetchone()
            assert row[0] == "u3" and str(row[1]) == "14" and row[2]
        finally:
            _cleanup(fid)

    def test_failure_not_written_retryable(self):
        fid = _insert(skill_name="sk", skill_scope="repo", task_id="t-5",
                      repo_key="gitcode:o/r")
        try:
            with mock.patch.object(conv, "_create_provider_issue",
                                   side_effect=RuntimeError("net")) as m, \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")):
                conv.convert_pending_feedback(limit=10)
            with db_lock:
                row = db.execute("SELECT issue_url, converted_at FROM user_feedback WHERE id=?",
                                 (fid,)).fetchone()
            assert row[0] == "" and row[1] is None
            with mock.patch.object(conv, "_create_provider_issue",
                                   side_effect=RuntimeError("net")) as m2, \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")):
                conv.convert_pending_feedback(limit=10)
            assert m2.called
        finally:
            _cleanup(fid)

    def test_user_with_repo_key_converted_opinion_skipped(self):
        a = _insert(source="agent", title="agent的", task_id="t-6",
                    skill_name="sk", skill_scope="repo", repo_key="gitcode:o/r")
        u = _insert(source="user", title="用户的", task_id="u-6",
                    skill_name="sk2", skill_scope="repo", repo_key="gitcode:o/r")
        opinion = _insert(source="user", title="纯意见", task_id="u-6b",
                          skill_name="", skill_scope="", repo_key="")
        done = _insert(source="agent", title="已转", task_id="t-6b",
                       skill_name="sk3", skill_scope="repo", repo_key="gitcode:o/r",
                       issue_url="u_done")
        try:
            with mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 15, "url": "u4"}) as m, \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")), \
                 mock.patch.object(conv, "_find_existing_open_issue", return_value=None):
                conv.convert_pending_feedback(limit=10)
            titles_called = [c[0][4] for c in m.call_args_list]
            assert "agent的" in titles_called
            assert "用户的" in titles_called
            assert "纯意见" not in titles_called
            assert "已转" not in titles_called
        finally:
            _cleanup(a, u, opinion, done)

    def test_deleted_excluded(self):
        fid = _insert(source="agent", title="删", task_id="t-7",
                      skill_name="sk", skill_scope="repo", repo_key="gitcode:o/r",
                      is_deleted=1)
        try:
            with mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 16, "url": "u5"}) as m, \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")):
                conv.convert_pending_feedback(limit=10)
            assert not m.called
        finally:
            _cleanup(fid)

class TestLinkedIssueExcludedFromPending:

    def test_linked_row_not_converted_unlinked_still_converted(self):
        linked = _insert(source="agent", title="已挂单", task_id="t-l1",
                         skill_name="sk", skill_scope="repo", repo_key="gitcode:o/r",
                         issue_id=4242)
        unlinked = _insert(source="agent", title="待建单", task_id="t-l2",
                           skill_name="sk", skill_scope="repo", repo_key="gitcode:o/r")
        try:
            with mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 61, "url": "u61"}) as m, \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")), \
                 mock.patch.object(conv, "_find_existing_open_issue", return_value=None):
                conv.convert_pending_feedback(limit=10)
            titles = [c[0][4] for c in m.call_args_list]
            assert "已挂单" not in titles
            assert "待建单" in titles
            with db_lock:
                row = db.execute("SELECT issue_url, issue_id FROM user_feedback WHERE id=?",
                                 (linked,)).fetchone()
            assert row[0] == "" and row[1] == 4242
        finally:
            _cleanup(linked, unlinked)

    def test_official_linked_row_still_converted(self):
        official = _insert(source="agent", title="官方已挂单", task_id="t-o1",
                           skill_name="grape-cli", skill_scope="official",
                           repo_key="gitcode:o/r", issue_id=4242)
        cli = _insert(source="agent", title="CLI平台类", task_id="t-o2",
                      skill_name="sk", skill_scope="repo", repo_key="gitcode:o/r",
                      issue_id=4242, feedback_kind="cli")
        try:
            with mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 71, "url": "u71"}) as m, \
                 mock.patch.object(conv, "_official_skills_target",
                                   return_value=("gitcode", "grape-dev", "grape-skills",
                                                 "GB")), \
                 mock.patch.object(conv, "_find_existing_open_issue", return_value=None):
                conv.convert_pending_feedback(limit=10)
            titles = [c[0][4] for c in m.call_args_list]
            assert "官方已挂单" in titles
            assert "CLI平台类" in titles
            with db_lock:
                rows = db.execute(
                    "SELECT issue_url FROM user_feedback WHERE id IN (?,?)",
                    (official, cli)).fetchall()
            assert {r[0] for r in rows} == {"u71"}
        finally:
            _cleanup(official, cli)


class TestFeedbackClaimAndTitleDedup:

    def test_claim_blocks_concurrent_duplicate(self):
        fid = _insert(source="agent", title="并发题", task_id="t-c1",
                      skill_name="sk", skill_scope="repo", repo_key="gitcode:o/r")
        try:
            with mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 51, "url": "u51"}) as m, \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")), \
                 mock.patch.object(conv, "_find_existing_open_issue", return_value=None):
                assert conv._claim(fid) is True
                assert conv._claim(fid) is False
                conv._release(fid)
                conv.convert_pending_feedback(limit=10)
                conv.convert_pending_feedback(limit=10)
            assert m.call_count == 1
            with db_lock:
                row = db.cursor().execute(
                    "SELECT issue_url, issue_number FROM user_feedback WHERE id=?",
                    (fid,)).fetchone()
            assert row[0] == "u51" and str(row[1]) == "51"
        finally:
            _cleanup(fid)

    def test_stale_claim_reclaimed(self):
        fid = _insert(source="agent", title="过期题", task_id="t-c2",
                      skill_name="sk", skill_scope="repo", repo_key="gitcode:o/r",
                      issue_url="pending:1:deadbeef")
        try:
            with mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 52, "url": "u52"}) as m, \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")), \
                 mock.patch.object(conv, "_find_existing_open_issue", return_value=None):
                conv.convert_pending_feedback(limit=10)
            assert m.call_count == 1
            with db_lock:
                row = db.cursor().execute(
                    "SELECT issue_url FROM user_feedback WHERE id=?", (fid,)).fetchone()
            assert row[0] == "u52"
        finally:
            _cleanup(fid)

    def test_reuse_existing_open_issue_by_title(self):
        fid = _insert(source="agent", title="复用题（已存在）", task_id="t-c3",
                      skill_name="sk", skill_scope="repo", repo_key="gitcode:o/r")
        try:
            seen = {}

            def _fake_request(method, url, token, body=None):
                seen["url"] = url
                return [{"number": 77, "title": "复用题 (已存在)"}]

            fake_mod = type("M", (), {
                "API_BASE": "https://example.invalid/api/v5",
                "request": staticmethod(_fake_request),
            })
            with mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 99, "url": "u99"}) as m, \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")), \
                 mock.patch.object(conv, "_provider_module", return_value=fake_mod):
                conv.convert_pending_feedback(limit=10)
            assert not m.called
            assert "state=opened" in seen["url"]
            with db_lock:
                row = db.cursor().execute(
                    "SELECT issue_url, issue_number FROM user_feedback WHERE id=?",
                    (fid,)).fetchone()
            assert str(row[1]) == "77" and row[0]
        finally:
            _cleanup(fid)

    def test_claim_released_on_create_failure(self):
        fid = _insert(source="agent", title="失败题", task_id="t-c4",
                      skill_name="sk", skill_scope="repo", repo_key="gitcode:o/r")
        try:
            with mock.patch.object(conv, "_create_provider_issue",
                                   side_effect=RuntimeError("boom")) as m, \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")), \
                 mock.patch.object(conv, "_find_existing_open_issue", return_value=None):
                res = conv.convert_pending_feedback(limit=10)
            assert m.call_count == 1 and res["failed"] == 1
            with db_lock:
                row = db.cursor().execute(
                    "SELECT issue_url FROM user_feedback WHERE id=?", (fid,)).fetchone()
            assert (row[0] or "") == ""
        finally:
            _cleanup(fid)


class TestRepoKeyRouteUnpack:

    def test_repo_target_three_tuple_unpack(self):
        assert conv._repo_target("gitcode:o/r") == ("gitcode", "o", "r")
        assert conv._repo_target("github:o/r") == ("github", "o", "r")
        assert conv._repo_target("o/r") == ("gitcode", "o", "r")
        assert conv._repo_target("") == ("gitcode", "", "")

    def test_repo_bot_token_provider_from_three_tuple(self):
        providers = []

        class _Mod:
            @staticmethod
            def bot_token(repo_key):
                return f"T:{repo_key}"

        def _pm(provider):
            providers.append(provider)
            return _Mod

        with mock.patch.object(conv, "_provider_module", side_effect=_pm):
            assert conv._repo_bot_token("github:o/r") == "T:github:o/r"
            assert conv._repo_bot_token("o/r") == "T:o/r"
        assert providers == ["github", "gitcode"]


class TestTitleClip:

    @staticmethod
    def _fake_provider_module(issues=None, seen=None):
        class _Mod:
            API_BASE = "https://example.invalid/api/v5"

            @staticmethod
            def request(method, url, token, payload=None):
                if seen is not None:
                    seen.setdefault(method, []).append(
                        payload if payload is not None else url)
                if method == "GET":
                    return list(issues or [])
                return {"number": 88}

        return _Mod

    def test_long_title_clipped_before_create(self):
        seen = {}
        mod = self._fake_provider_module(seen=seen)
        long_title = "长" * 350
        with mock.patch.object(conv, "_provider_module", return_value=mod), \
             mock.patch("src.domains.runtime.vcs.providers.translate_inbound",
                        side_effect=lambda p, res, act, neutral, ctx: neutral):
            conv._create_provider_issue("gitcode", "o", "r", "B", long_title, "body")
            conv._create_provider_issue("gitcode", "o", "r", "B", "短标题", "body")
        long_sent, short_sent = seen["POST"][0]["title"], seen["POST"][1]["title"]
        assert len(long_sent) <= 200 and long_sent.endswith("…")
        assert long_sent.startswith("长" * 10)
        assert short_sent == "短标题"

    def test_clipped_title_reuse_existing_issue(self):
        long_title = "超" * 350
        clipped = "超" * 199 + "…"
        fid = _insert(source="agent", title=long_title, task_id="t-clip-1",
                      skill_name="sk", skill_scope="repo", repo_key="gitcode:o/r")
        seen = {}
        try:
            mod = self._fake_provider_module(issues=[{"number": 77, "title": clipped}],
                                             seen=seen)
            with mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 99, "url": "u99"}) as m, \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")), \
                 mock.patch.object(conv, "_provider_module", return_value=mod):
                conv.convert_pending_feedback(limit=10)
            assert not m.called
            assert "state=opened" in seen["GET"][0]
            with db_lock:
                row = db.cursor().execute(
                    "SELECT issue_url, issue_number FROM user_feedback WHERE id=?",
                    (fid,)).fetchone()
            assert str(row[1]) == "77" and row[0]
        finally:
            _cleanup(fid)


def _fail_count(fid):
    with db_lock:
        row = db.cursor().execute(
            "SELECT convert_fail_count FROM user_feedback WHERE id=?", (fid,)).fetchone()
    return int(row[0] or 0)


class TestConvertFailureObservability:

    def test_consecutive_failure_escalates_to_error(self):
        fid = _insert(source="agent", title="连败题", task_id="t-f1",
                      skill_name="sk", skill_scope="repo", repo_key="gitcode:o/r")
        try:
            with mock.patch.object(conv, "_create_provider_issue",
                                   side_effect=RuntimeError("boom")), \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")), \
                 mock.patch.object(conv, "_find_existing_open_issue", return_value=None), \
                 mock.patch.object(conv, "log") as lg:
                conv.convert_pending_feedback(limit=10)
                conv.convert_pending_feedback(limit=10)
                assert lg.error.call_count == 0
                assert _fail_count(fid) == 2
                conv.convert_pending_feedback(limit=10)
            assert lg.error.call_count == 1
            assert "consecutive=3" in lg.error.call_args[0][0]
            assert "create failed" in lg.error.call_args[0][0]
            assert _fail_count(fid) == 3
        finally:
            _cleanup(fid)

    def test_error_only_on_threshold_crossing_not_every_round(self):
        fid = _insert(source="agent", title="节流题", task_id="t-f1b",
                      skill_name="sk", skill_scope="repo", repo_key="gitcode:o/r")
        try:
            with mock.patch.object(conv, "_create_provider_issue",
                                   side_effect=RuntimeError("boom")), \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")), \
                 mock.patch.object(conv, "_find_existing_open_issue", return_value=None), \
                 mock.patch.object(conv, "log") as lg:
                for _ in range(7):
                    conv.convert_pending_feedback(limit=10)
            assert lg.error.call_count == 1, \
                f"7 轮连败只应 1 条 ERROR（跨越轮），实际 {lg.error.call_count}"
            assert "consecutive=3" in lg.error.call_args[0][0]
            assert _fail_count(fid) == 7
        finally:
            _cleanup(fid)

    def test_policy_skip_not_counted_as_failure(self):
        fid = _insert(source="agent", title="开关题", task_id="t-f1c",
                      skill_name="sk", skill_scope="official",
                      repo_key="gitcode:o/r")
        try:
            with mock.patch.object(conv, "GRAPE_FEEDBACK_OFFICIAL_ISSUE", "0"), \
                 mock.patch.object(conv, "log") as lg:
                for _ in range(5):
                    conv.convert_pending_feedback(limit=10)
            assert _fail_count(fid) == 0
            assert lg.error.call_count == 0
        finally:
            _cleanup(fid)

    def test_unroutable_empty_repo_key_not_counted_as_failure(self):
        fid = _insert(source="agent", title="无键题", task_id="t-f1d",
                      skill_name="sk", skill_scope="repo", repo_key="")
        try:
            with mock.patch.object(conv, "log") as lg:
                for _ in range(5):
                    conv.convert_pending_feedback(limit=10)
            assert _fail_count(fid) == 0
            assert lg.error.call_count == 0
        finally:
            _cleanup(fid)

    def test_real_failure_still_counts_and_escalates(self):
        fid = _insert(source="agent", title="无token题", task_id="t-f1e",
                      skill_name="sk", skill_scope="repo", repo_key="gitcode:o/r")
        try:
            with mock.patch.object(conv, "_repo_bot_token", return_value=""), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")), \
                 mock.patch.object(conv, "log") as lg:
                for _ in range(3):
                    conv.convert_pending_feedback(limit=10)
            assert _fail_count(fid) == 3
            assert lg.error.call_count == 1
            assert "no bot token" in lg.error.call_args[0][0]
        finally:
            _cleanup(fid)

    def test_target_resolve_failure_is_counted_and_keeps_substring(self):
        fid = _insert(source="agent", title="路由崩", task_id="t-f2",
                      skill_name="sk", skill_scope="repo", repo_key="gitcode:o/r")
        try:
            with mock.patch.object(conv, "_repo_target",
                                   side_effect=ValueError(
                                       "too many values to unpack (expected 2)")), \
                 mock.patch.object(conv, "log") as lg:
                res = conv.convert_pending_feedback(limit=10)
            assert res["skipped"] == 1 and _fail_count(fid) == 1
            assert "target resolve failed" in lg.warning.call_args[0][0]
        finally:
            _cleanup(fid)

    def test_success_resets_fail_count(self):
        fid = _insert(source="agent", title="先败后成", task_id="t-f3",
                      skill_name="sk", skill_scope="repo", repo_key="gitcode:o/r")
        try:
            with mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")), \
                 mock.patch.object(conv, "_find_existing_open_issue", return_value=None):
                with mock.patch.object(conv, "_create_provider_issue",
                                       side_effect=RuntimeError("boom")):
                    conv.convert_pending_feedback(limit=10)
                    conv.convert_pending_feedback(limit=10)
                assert _fail_count(fid) == 2
                with mock.patch.object(conv, "_create_provider_issue",
                                       return_value={"number": 91, "url": "u91"}):
                    conv.convert_pending_feedback(limit=10)
            with db_lock:
                row = db.cursor().execute(
                    "SELECT issue_url FROM user_feedback WHERE id=?", (fid,)).fetchone()
            assert row[0] == "u91"
            assert _fail_count(fid) == 0
        finally:
            _cleanup(fid)
