"""缺陷指纹去重 + 24h 配额测试（灌单事故回归）。

事故背景
--------
`feedback_issue_converter` 原有的幂等只比「标题归一化全等」：agent 每次换措辞写
标题，同一缺陷就各建一条 Issue；出口故障恢复时一次性补建会放大成灌单。

本文件锁住新行为：
- 同缺陷（锚点集一致）不同措辞的反馈 → 只建 1 条，其余标 `conversion_state='throttled'`
- 不同缺陷 → 照常各建一条（不能误并）
- 锚点不足（无 actual/evidence/repro 或无硬标识）→ 退回原行为，不误拦
- 每目标仓 24h 熔断上限（FEEDBACK_ISSUE_TARGET_DAILY）生效
- `source='user'` 真人反馈不受指纹/配额限制（稀缺信号不能被静默吞掉）
- 跨窗口（次日）同缺陷允许再建一条
"""
import os
import uuid

import pytest
from unittest import mock

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import src.api.feedback_issue_converter as conv
from src.api.feedback_defect_fp import anchors_of, defect_fingerprint, parse_fields
from src.kernel.session_manager import db, db_lock

_SAME_A = ("source_agent=coding; skill=repo-x; "
           "evidence=pre-push hook failed: distributed_locks table missing; "
           "actual=ImportError: cannot import name branch_guard from "
           "skills.repo.distributed_locks (skills/repo/pre_push.py:12)")
_SAME_B = ("source_agent=coding; skill=repo-x; "
           "evidence=distributed_locks again missing, branch_guard import broken; "
           "actual=ImportError: cannot import name branch_guard from "
           "skills.repo.distributed_locks (dist/pre_push.py:87) sha=e9c1f2a3b4d5")
_DIFF = ("source_agent=coding; skill=repo-x; "
         "evidence=env dump shows nothing; "
         "actual=missing env grape_session_token blocks worker startup")


def _insert(title, description, source="agent", task_id=None,
            repo_key="gitcode:o/r", skill_name="sk-x", skill_scope="repo",
            is_deleted=0, issue_url=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO user_feedback "
            "(user_id, username, category, title, description, repo_key, status, source, "
            "task_id, skill_id, skill_name, skill_scope, issue_url, issue_number, "
            "converted_at, is_deleted, agent_type, fail_summary, event_seq) "
            "VALUES (?,?,?,?,?,?,'open',?,?,?,?,?,?,?,NULL,?,?,?,?)",
            (0, "", "bug", title, description, repo_key, source,
             task_id or f"t-{uuid.uuid4().hex[:8]}", 0, skill_name, skill_scope,
             issue_url, "", is_deleted, "coding", "sum", None))
        db.commit()
        return c.lastrowid


def _cleanup(*fids):
    with db_lock:
        for f in fids:
            db.execute("DELETE FROM user_feedback WHERE id=?", (f,))
        db.execute("DELETE FROM grape_t_feedback_issue_quota "
                   "WHERE quota_key LIKE 'gitcode:o/r%'")
        db.commit()


def _row(fid):
    with db_lock:
        return db.execute(
            "SELECT issue_url, conversion_state, defect_fp, handler_remark "
            "FROM user_feedback WHERE id=?", (fid,)).fetchone()


def _titles_created(m, *titles):
    """只数「属于本用例标题」的建单调用，隔离其他测试模块残留的待转换行。"""
    return [c for c in m.call_args_list if c.args[4] in titles]


class TestDefectFingerprint:
    def test_parse_fields_takes_first_occurrence(self):
        f = parse_fields("skill=a; actual=boom; actual=later")
        assert f["skill"] == "a" and f["actual"] == "boom"

    def test_same_defect_different_noise_same_fp(self):
        assert defect_fingerprint("gitcode:o/r", "repo-x", _SAME_A) == \
            defect_fingerprint("gitcode:o/r", "repo-x", _SAME_B)

    def test_no_anchors_no_fingerprint(self):
        assert defect_fingerprint("gitcode:o/r", "repo-x", "actual=something went wrong") == ""

    def test_soft_anchors_only_no_fingerprint(self):
        # 全部是通用词 → 不产出指纹（否则所有反馈会被并成一条）
        assert defect_fingerprint("gitcode:o/r", "repo-x", "actual=skill error failed") == ""

    def test_anchors_drop_sha_and_numbers(self):
        a = anchors_of("ImportError x 12 at /tmp/a.py sha=deadbeefcafe")
        b = anchors_of("ImportError x 13 at /opt/b.py")
        assert a == b


class TestConverterDedupeQuota:
    @pytest.fixture(autouse=True)
    def _isolate_repo_rows(self):
        """隔离本仓待转换行与配额台账：整目录跑时别的模块会留下 gitcode:o/r 的行/计数，
        它们在 limit=200 的同一轮里被处理，会让「建单次数」「熔断计数」断言失真。"""
        def _wipe():
            with db_lock:
                db.execute("DELETE FROM user_feedback WHERE repo_key LIKE 'gitcode:o/r%'")
                db.execute("DELETE FROM grape_t_feedback_issue_quota "
                           "WHERE quota_key LIKE 'gitcode:o/r%'")
                db.commit()
        _wipe()
        yield
        _wipe()

    def test_same_defect_creates_one_and_throttles_rest(self):
        f1 = _insert("pre-push 失败 distributed_locks", _SAME_A)
        f2 = _insert("branch_guard 导入报错", _SAME_B)
        try:
            with mock.patch.object(conv, "_find_existing_open_issue", return_value=None), \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")), \
                 mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 1, "url": "u1"}) as m:
                conv.convert_pending_feedback(limit=200)
            assert len(_titles_created(m, "pre-push 失败 distributed_locks",
                                       "branch_guard 导入报错")) == 1
            r1, r2 = _row(f1), _row(f2)
            assert r1[0] == "u1" and r2[0] == ""
            assert r2[1] == "throttled" and "同缺陷" in (r2[3] or "")
            assert r1[2] and r1[2] == r2[2], "指纹应落到建单行，被限流行同指纹"
        finally:
            _cleanup(f1, f2)

    def test_throttled_row_not_rescanned(self):
        f1 = _insert("dup A", _SAME_A)
        f2 = _insert("dup B", _SAME_B)
        try:
            with mock.patch.object(conv, "_find_existing_open_issue", return_value=None), \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")), \
                 mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 1, "url": "u1"}) as m:
                conv.convert_pending_feedback(limit=200)
                conv.convert_pending_feedback(limit=200)
            # 二轮不得再对 throttled 行建单（conversion_state 已把它移出待转换队列）
            assert len(_titles_created(m, "dup A", "dup B")) == 1
            assert _row(f2)[1] == "throttled"
        finally:
            _cleanup(f1, f2)

    def test_different_defects_both_created(self):
        f1 = _insert("缺陷一", _SAME_A)
        f2 = _insert("缺陷二", _DIFF)
        try:
            with mock.patch.object(conv, "_find_existing_open_issue", return_value=None), \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")), \
                 mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 2, "url": "u2"}) as m:
                conv.convert_pending_feedback(limit=200)
            assert len(_titles_created(m, "缺陷一", "缺陷二")) == 2
        finally:
            _cleanup(f1, f2)

    def test_unanchored_feedback_falls_back(self):
        f1 = _insert("无锚点一", "actual=something went wrong")
        f2 = _insert("无锚点二", "actual=something went wrong")
        try:
            with mock.patch.object(conv, "_find_existing_open_issue", return_value=None), \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")), \
                 mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 3, "url": "u3"}) as m:
                conv.convert_pending_feedback(limit=200)
            # 锚点不足 → 不做指纹去重，两条都建（宁可漏合并，不误并）
            assert len(_titles_created(m, "无锚点一", "无锚点二")) == 2
        finally:
            _cleanup(f1, f2)

    def test_target_daily_cap(self, monkeypatch):
        monkeypatch.setenv("FEEDBACK_ISSUE_TARGET_DAILY", "1")
        f1 = _insert("熔断一", _SAME_A)
        f2 = _insert("熔断二", _DIFF)
        try:
            with mock.patch.object(conv, "_find_existing_open_issue", return_value=None), \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")), \
                 mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 4, "url": "u4"}) as m:
                conv.convert_pending_feedback(limit=200)
            assert len(_titles_created(m, "熔断一", "熔断二")) == 1
            # 仓级熔断是「暂停」：未建的那条必须还留在待转换队列里（次日继续），
            # 不能被标成 throttled 永久丢掉——积压期间那会吞掉真缺陷。
            pending = [r for r in (_row(f1), _row(f2))
                       if r[0] == "" and r[1] == ""]
            assert len(pending) == 1
        finally:
            _cleanup(f1, f2)

    def test_user_feedback_never_throttled(self, monkeypatch):
        monkeypatch.setenv("FEEDBACK_ISSUE_DEFECT_DAILY", "1")
        f1 = _insert("agent 同缺陷", _SAME_A)
        f2 = _insert("用户反馈同缺陷", _SAME_A, source="user")
        try:
            with mock.patch.object(conv, "_find_existing_open_issue", return_value=None), \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")), \
                 mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 5, "url": "u5"}) as m:
                conv.convert_pending_feedback(limit=200)
            assert len(_titles_created(m, "agent 同缺陷", "用户反馈同缺陷")) == 2
            assert _row(f2)[0] == "u5"
        finally:
            _cleanup(f1, f2)

    def test_next_window_allows_same_defect_again(self, monkeypatch):
        f1 = _insert("窗口一", _SAME_A)
        f2 = None
        try:
            with mock.patch.object(conv, "_find_existing_open_issue", return_value=None), \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")), \
                 mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 6, "url": "u6"}) as m:
                conv.convert_pending_feedback(limit=200)
                f2 = _insert("窗口二", _SAME_B)
                monkeypatch.setattr(conv, "_quota_window", lambda now=None: "29990102")
                conv.convert_pending_feedback(limit=200)
            assert len(_titles_created(m, "窗口一", "窗口二")) == 2
        finally:
            _cleanup(f1, *([f2] if f2 else []))

    def test_noise_words_are_not_anchors(self):
        anchors = anchors_of("actual=TimeoutError: lock wait timeout from branch_guard")
        assert "branch_guard" in anchors
        for noise in ("from", "lock", "wait", "timeout"):
            assert noise not in anchors

    def test_create_failure_releases_reserved_quota(self):
        """建单失败必须回滚占位：否则这一格配额被失败吃掉，缺陷要等明天才能再建。"""
        f1 = _insert("失败回滚", _SAME_A)
        try:
            with mock.patch.object(conv, "_find_existing_open_issue", return_value=None), \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")), \
                 mock.patch.object(conv, "_create_provider_issue",
                                   side_effect=RuntimeError("net")):
                conv.convert_pending_feedback(limit=200)
            assert _row(f1)[0] == ""
            # 下一轮仍能建单（占位已回滚）
            with mock.patch.object(conv, "_find_existing_open_issue", return_value=None), \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")), \
                 mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 7, "url": "u7"}):
                conv.convert_pending_feedback(limit=200)
            assert _row(f1)[0] == "u7"
        finally:
            _cleanup(f1)

    def test_throttle_marks_rows_when_claim_disabled(self, monkeypatch):
        """FEEDBACK_CLAIM=0 时不写占位，限流标记仍然要能落到行上（QA I2）。"""
        f1 = _insert("无占位一", _SAME_A)
        f2 = _insert("无占位二", _SAME_B)
        try:
            monkeypatch.setattr(conv, "_CLAIM_ON", False)
            with mock.patch.object(conv, "_find_existing_open_issue", return_value=None), \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")), \
                 mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 8, "url": "u8"}):
                conv.convert_pending_feedback(limit=200)
            assert _row(f1)[0] == "u8"
            assert _row(f2)[1] == "throttled"
        finally:
            _cleanup(f1, f2)

    def test_schema_not_ready_pauses_loudly(self, monkeypatch):
        """迁移未收敛时转换器必须停摆（ERROR + 0 建单），不能静默空转（QA C3）。"""
        f1 = _insert("台账未就绪", _SAME_A)
        try:
            monkeypatch.setattr(conv._mgmt_public, "feedback_issue_quota_ready",
                                lambda: False)
            with mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 9, "url": "u9"}) as m:
                result = conv.convert_pending_feedback(limit=200)
            assert m.call_count == 0
            assert result.get("schema_not_ready") == 1
            assert _row(f1)[0] == ""
        finally:
            _cleanup(f1)

    def test_quota_insert_is_duplicate_safe(self):
        """补 0 行必须幂等：并发首建同一 (window, key) 只留一行、不抛键冲突（B1）。

        `INSERT OR IGNORE` 在 SQLite 原生、在 MySQL 由 mysql_compat 翻成
        `INSERT IGNORE`；这里锁住「重复执行不报错且只一行」的语义。
        """
        from src.domains.mgmt import public as mp
        key = "gitcode:o/r|fp:dupsafe"
        window = "19990101"
        with db_lock:
            db.execute("DELETE FROM grape_t_feedback_issue_quota WHERE quota_key=?", (key,))
            db.commit()
        try:
            for _ in range(3):
                mp.exec_any("feedback_issue_quota_insert", (key, window, "2026-01-01 00:00:00"))
            # 3 次补行不抛错、只留一行（计数仍为 0）；再按上限 1 占位：
            # 第一次占到，第二次限流——证明占位与判定落在同一条关键行上。
            assert mp.feedback_issue_quota_count(key, window) == 0
            assert mp.feedback_issue_quota_acquire(key, window, 1) == "ok"
            assert mp.feedback_issue_quota_count(key, window) == 1
            assert mp.feedback_issue_quota_acquire(key, window, 1) == "throttled"
        finally:
            with db_lock:
                db.execute("DELETE FROM grape_t_feedback_issue_quota WHERE quota_key=?", (key,))
                db.commit()

    def test_quota_error_is_not_raised(self, monkeypatch):
        """台账写失败不能抛穿：acquire 降级成 'error' 返回（B1）。"""
        from src.domains.mgmt import public as mp

        def _boom(*a, **k):
            raise RuntimeError("lock wait timeout")

        monkeypatch.setattr(mp, "exec_any", _boom)
        monkeypatch.setattr(mp, "_QUOTA_ERR_WARN_AT", [0.0])
        assert mp.feedback_issue_quota_acquire("k", "19990101", 1) == "error"

    def test_quota_error_defers_row_and_keeps_converting(self, monkeypatch):
        """配额台账瞬时故障 → 本行放回待转换、不标 throttled，其它组照常建单（B1）。"""
        f1 = _insert("台账抖一", _SAME_A)
        # 另一条刻意只用软词（无硬标识 → 不产指纹），走仓级闸门而非指纹闸门
        f2 = _insert("台账抖二", "source_agent=coding; skill=repo-x; "
                                "actual=worker startup blocked by missing configuration")
        orig = conv._mgmt_public.feedback_issue_quota_acquire
        bad_fp = defect_fingerprint("gitcode:o/r", "sk-x", _SAME_A)
        assert bad_fp, "样例必须产出指纹，否则本用例覆盖不到指纹闸门"

        def _flaky(key, window, limit):
            # 只让「同缺陷指纹」这条键失败，仓级键仍正常
            return "error" if key.endswith(f"|fp:{bad_fp}") else orig(key, window, limit)

        monkeypatch.setattr(conv._mgmt_public, "feedback_issue_quota_acquire", _flaky)
        try:
            with mock.patch.object(conv, "_find_existing_open_issue", return_value=None), \
                 mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")), \
                 mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 11, "url": "u11"}) as m:
                result = conv.convert_pending_feedback(limit=200)
            assert result["deferred"] >= 1
            # 失败的那条既不建单也不被消费：仍留在待转换队列
            assert _row(f1)[0] == ""
            assert _row(f1)[1] in ("", None)
            # 另一条不同缺陷照常建单（整轮没有中止）
            assert _row(f2)[0] == "u11"
            assert m.call_count >= 1
        finally:
            _cleanup(f1, f2)

    def test_quota_insert_sql_translates_for_mysql(self):
        """MySQL 方言下补行语句必须翻成 `INSERT IGNORE`（B1 的跨后端等价性）。"""
        from src.domains.mgmt import public as mp
        from src.kernel.mysql_compat import translate_sql
        sql = mp._ANY_QUERIES["feedback_issue_quota_insert"]
        assert "INSERT OR IGNORE INTO" in sql
        assert translate_sql(sql).startswith("INSERT IGNORE INTO")

    def test_http_code_anchor_needs_context(self):
        """裸三位数（行号/耗时）不算 HTTP 锚点，带 http/status 前缀才算（QA F1）。"""
        bare = anchors_of("actual=Traceback at pre_push.py:500 while retrying 502ms")
        assert not any(a.startswith("http") for a in bare)
        ctx = anchors_of("actual=push rejected, status code 403 from remote")
        assert "http403" in ctx
