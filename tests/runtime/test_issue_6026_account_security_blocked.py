"""Issue #6026：上游账号安全策略拦截回帖 → 结构化错误码 / 失败落库 / 需人工处理终态。

覆盖：
1. 特征分类：400 + 安全策略文案 → ACCOUNT_SECURITY_BLOCKED（retryable=False）；
   成功文案（已开启 2FA）不误判；5xx 不误判。
2. VcsApiClient：上游 HTTP 400 安全策略错误体 → error_code/retryable/action/account。
3. runtime 收尾：Agent 自报 completed 但结论含拦截原因 → 任务终态 blocked（非 completed），
   errors 含 error_code 且可聚合，事件 result 含结论 + 原因 + 动作。
4. 阻塞分类：stall_observe 识别为 account_security（与 401/403 区分）。
"""
import json
import os
import sqlite3
import sys
import threading
import urllib.error
from unittest.mock import patch

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


# ── 1. 特征分类 ──────────────────────────────────────────────
class TestClassifier:
    def test_400_security_policy_is_blocked(self):
        from src.kernel.account_security import (
            ACCOUNT_SECURITY_BLOCKED, is_account_security_blocked, build_error_detail)
        text = '{"message":"账号安全评级较低，请完成两步验证或绑定第三方账号后重试"}'
        assert is_account_security_blocked(400, text) is True
        detail = build_error_detail(400, text, account="blocked_user")
        assert detail["error_code"] == ACCOUNT_SECURITY_BLOCKED
        assert detail["retryable"] is False
        assert "邮箱验证" in detail["action"] and "两步验证" in detail["action"]
        assert "blocked_user" in detail["account"]

    def test_success_text_not_blocked(self):
        from src.kernel.account_security import is_account_security_blocked
        assert is_account_security_blocked(200, "已开启两步验证，回帖成功") is False
        assert is_account_security_blocked(400, "参数错误：body 不能为空") is False

    def test_plain_auth_failures_not_blocked(self):
        """判断项收窄：普通邮箱验证失败 / 泛化 403 security policy 不归 account_security。"""
        from src.kernel.account_security import is_account_security_blocked
        assert is_account_security_blocked(None, "邮箱验证失败，请重试") is False
        assert is_account_security_blocked(
            403, "permission denied, security policy") is False

    def test_5xx_not_blocked(self):
        from src.kernel.account_security import is_account_security_blocked
        assert is_account_security_blocked(500, "账号安全策略服务暂时不可用") is False

    def test_detect_task_text(self):
        from src.kernel.account_security import detect_in_task_text, ACCOUNT_SECURITY_BLOCKED
        reason = detect_in_task_text(
            "本任务回帖失败：评论发布被账号安全策略拦截（HTTP 400，需 2FA/第三方绑定），"
            "重试 1 次失败")
        assert reason and reason["error_code"] == ACCOUNT_SECURITY_BLOCKED
        assert reason["retryable"] is False
        assert "受影响账号" in reason["action"]

    def test_strong_phrase_without_self_report_not_blocked(self):
        """验收 2 回归：仅引用/描述强句式、未自述本任务失败 → 不得判 blocked。"""
        from src.kernel.account_security import detect_in_task_text
        assert detect_in_task_text(
            "修复：detect_in_task_text 改为仅匹配"
            "「评论/回帖发布被账号安全策略拦截」强句式，避免误判。") is None

    def test_success_text_discussing_topic_not_blocked(self):
        """验收 2 回归：仅讨论该主题的成功任务（coding 结论/QA 报告/文档）不得误判。"""
        from src.kernel.account_security import detect_in_task_text
        # QA 复现实例：coding 任务结论描述「已结构化 / 终态 blocked」而非本任务回帖被拦截
        assert detect_in_task_text(
            "账号安全策略拦截已结构化（ACCOUNT_SECURITY_BLOCKED），任务终态 blocked；"
            "已新增特征匹配、VCS 映射与看板统计，全部测试通过") is None
        # QA 审查报告 / Spec 文本
        assert detect_in_task_text(
            "Spec 风险：泛化安全词+失败词会把讨论该主题的成功任务误置 blocked；"
            "ACCOUNT_SECURITY_BLOCKED 已落 errors，验收通过") is None
        # QA 复审原样复现：含强句式但自述「本任务自身回帖正常」+ 成功语义 → 不得误判
        assert detect_in_task_text(
            "已修复：评论被账号安全策略拦截时任务终态改为 blocked"
            "（本任务自身回帖正常，已成功发布）。") is None
        # QA 复审原样复现：结论含强句式 + 已上线/测试全部通过 成功语义 → 不得误判
        assert detect_in_task_text(
            "结论：账号安全策略拦截回帖的处理已上线，回帖发布被账号安全策略拦截的"
            "强句式已收窄。测试全部通过。") is None
        # 单纯成功描述
        assert detect_in_task_text("已开启两步验证，评论发布成功") is None

    def test_success_text_with_bare_subject_not_blocked(self):
        """QA 第四轮复审阻断项：裸主语词不得作为自述失败证据，成功结论不得误置 blocked。"""
        from src.kernel.account_security import detect_in_task_text
        assert detect_in_task_text(
            "本任务完成。评论被账号安全策略拦截的日志已归档。") is None
        assert detect_in_task_text(
            "本任务已开启两步验证，评论被账号安全策略拦截的风险已排除") is None
        assert detect_in_task_text(
            "本任务实现了修复：评论被账号安全策略拦截时改为 blocked，已合并代码。") is None

    def test_remedy_narrative_not_blocked(self):
        """QA 第五轮阻断项：把「回帖失败」当作被修复对象的成功叙述不得误判。"""
        from src.kernel.account_security import detect_in_task_text
        assert detect_in_task_text(
            "本任务修复了回帖失败的问题：评论被账号安全策略拦截时任务终态改为 blocked"
        ) is None
        assert detect_in_task_text(
            "本任务处理了回帖失败：评论被账号安全策略拦截的场景已改为 blocked"
        ) is None
        assert detect_in_task_text(
            "修复回帖失败：评论被账号安全策略拦截时置 blocked"
        ) is None

    def test_remedy_narrative_still_detects_real_failure(self):
        """收窄不得放过真正的自身失败：处理/修复回帖「时」失败仍是失败证据。"""
        from src.kernel.account_security import detect_in_task_text
        reason = detect_in_task_text(
            "本任务处理回帖时失败：评论被账号安全策略拦截")
        assert reason is not None
        reason = detect_in_task_text(
            "本任务回帖失败：评论被账号安全策略拦截，失败原因已记录")
        assert reason is not None

    def test_structured_error_preferred(self):
        from src.kernel.account_security import find_structured_error
        entries = [
            "普通诊断",
            {"error_code": "ACCOUNT_SECURITY_BLOCKED", "message": "上游 400",
             "account": "bot_acct"},
        ]
        reason = find_structured_error(entries)
        assert reason and reason["error_code"] == "ACCOUNT_SECURITY_BLOCKED"
        assert reason["account"] == "bot_acct"
        assert find_structured_error(["nothing here"]) is None


# ── 2. VcsApiClient 错误映射 ────────────────────────────────
class TestVcsClient:
    def test_http_400_security_maps_code(self):
        from src.domains.runtime.vcs.api_client import VcsApiClient
        client = VcsApiClient("gitcode", "tok", "owner", "repo")
        body = b'{"message":"account security rating too low, complete 2FA / bind third party"}'
        err = urllib.error.HTTPError(
            "https://example.test/x", 400, "Bad Request", {}, None)
        err.read = lambda: body
        with patch("src.kernel.upstream_http.open_with_policy", side_effect=err):
            out = client._do_request("https://example.test/x", "POST", {"body": "hi"})
        assert out["status_code"] == 400
        assert out["error_code"] == "ACCOUNT_SECURITY_BLOCKED"
        assert out["retryable"] is False
        assert "两步验证" in out["action"]

    def test_security_400_not_retried(self):
        """验收 1：账号安全拦截确定性失败，只发 1 次、无同身份重试。"""
        from src.domains.runtime.vcs.api_client import VcsApiClient
        client = VcsApiClient("gitcode", "tok", "owner", "repo")
        body = b'{"message":"account security rating too low, complete 2FA"}'
        calls = []

        def _raise(req, timeout=0):
            calls.append(1)
            err = urllib.error.HTTPError(
                "https://example.test/x", 400, "Bad Request", {}, None)
            err.read = lambda: body
            raise err

        with patch("src.kernel.upstream_http.open_with_policy", side_effect=_raise):
            out = client._do_request("https://example.test/x", "POST", {"body": "hi"})
        assert out["error_code"] == "ACCOUNT_SECURITY_BLOCKED"
        assert out["retryable"] is False
        assert len(calls) == 1, f"账号安全拦截不得重试，实际请求 {len(calls)} 次"


# ── 3. stall_observe 阻塞分类 ───────────────────────────────
class TestBlockedClassification:
    def test_account_security_kind(self):
        from src.domains.runtime.engine import stall_observe as so
        r = so.classify_blocking_error(
            "HTTP 400 账号安全策略拦截：请完成邮箱验证、两步验证或绑定第三方账号")
        assert r and r["kind"] == so.BLOCK_KIND_ACCOUNT_SECURITY
        assert r["error_code"] == "ACCOUNT_SECURITY_BLOCKED"
        assert r["retryable"] is False

    def test_plain_400_stays_none(self):
        from src.domains.runtime.engine import stall_observe as so
        assert so.classify_blocking_error("HTTP 400 body 不能为空") is None


# ── 4. runtime 收尾：blocked + errors + 事件可见 ─────────────
@pytest.fixture()
def svc_db(monkeypatch):
    from src.domains.runtime.engine import service as svc
    test_db = sqlite3.connect(":memory:", check_same_thread=False)
    test_db.execute("PRAGMA foreign_keys=OFF")
    test_db.executescript("""
    CREATE TABLE agent_tasks (
        id TEXT PRIMARY KEY, agent_session_id TEXT DEFAULT '', runtime_id INTEGER DEFAULT 0,
        event_seq INTEGER, issue_id TEXT DEFAULT '', repo_key TEXT DEFAULT '',
        agent_type TEXT DEFAULT '', skill TEXT DEFAULT '', skill_id INTEGER DEFAULT 0,
        prompt TEXT DEFAULT '', cwd TEXT DEFAULT '', runtime_session_id TEXT DEFAULT '',
        event_type TEXT DEFAULT '', account TEXT DEFAULT '', user_id INTEGER DEFAULT 0,
        repo_gitcode_token TEXT DEFAULT '', env_extra TEXT DEFAULT '{}',
        skill_files TEXT DEFAULT '{}', server_url TEXT DEFAULT '',
        issue_session_id TEXT DEFAULT '',
        project_info_files TEXT DEFAULT '{}', project_info_meta TEXT DEFAULT '{}',
        knowledge_files TEXT DEFAULT '{}', project_info_file_urls TEXT DEFAULT '{}',
        knowledge_file_urls TEXT DEFAULT '{}', attempts INTEGER DEFAULT 0,
        pool_agent_type TEXT DEFAULT '', affinity_runtime_id INTEGER DEFAULT 0,
        pool_tag TEXT DEFAULT '', pool_engine_ids TEXT DEFAULT '',
        status TEXT DEFAULT 'queued', stream_ended INTEGER DEFAULT 0, self_reported INTEGER DEFAULT 0,
        exit_code INTEGER, result_text TEXT DEFAULT '', errors TEXT DEFAULT '', stderr TEXT DEFAULT '',
        usage_json TEXT DEFAULT '{}', started_at TEXT, completed_at TEXT, created_at TEXT,
        user_gitcode_token TEXT DEFAULT ''
    );
    CREATE TABLE events (
        seq INTEGER PRIMARY KEY, repo_key TEXT, event_type TEXT, source TEXT, issue_id TEXT,
        title TEXT, summary TEXT, actor TEXT, payload TEXT DEFAULT '', agent_type TEXT,
        runtime TEXT, skill TEXT, status TEXT, exit_code INTEGER, duration REAL,
        agent_logs TEXT, result TEXT, structured_output TEXT, failure_info TEXT,
        created_at TEXT, started_at TEXT, completed_at TEXT, entity_type TEXT DEFAULT ''
    );
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT, status TEXT DEFAULT 'offline',
        healthy INTEGER DEFAULT 0, installed INTEGER DEFAULT 0, credential_id INTEGER DEFAULT 0,
        last_seen_at TEXT, scope TEXT DEFAULT '', busy_slots INTEGER DEFAULT 0,
        max_concurrent INTEGER DEFAULT 4, probe_status TEXT DEFAULT '',
        provider TEXT DEFAULT '', runtime_type TEXT DEFAULT '',
        runtime_info TEXT DEFAULT ''
    );
    CREATE TABLE task_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, created_at TEXT, content TEXT
    );
    """)
    monkeypatch.setattr(svc, "db", test_db)
    monkeypatch.setattr(svc, "db_lock", threading.Lock())
    import src.kernel.session_manager as _sm
    import src.domains.runtime.event_store as _es
    monkeypatch.setattr(_sm, "db", test_db)
    monkeypatch.setattr(_sm, "db_lock", threading.Lock())
    monkeypatch.setattr(_es, "db", test_db)
    monkeypatch.setattr(_es, "db_lock", threading.Lock())
    return test_db


def _seed_task(db, tid="t_6026"):
    db.execute(
        "INSERT INTO agent_tasks (id, repo_key, agent_type, status, created_at, started_at) "
        "VALUES (?, 'gitcode:acme/demo', 'vod', 'running', '2026-12-04T00:00:00+00:00', "
        "'2026-12-04T00:00:01+00:00')", (tid,))
    db.commit()
    return tid


class TestCompleteTaskBlocked:
    def test_blocked_terminal_and_errors(self, svc_db):
        from src.domains.runtime.engine import service
        tid = _seed_task(svc_db)
        result = json.dumps({
            "actions": ["分析需求"],
            "conclusion": "已完成功能点分析；本任务回帖失败：评论发布被账号安全策略拦截"
                          "（HTTP 400，需 2FA 或第三方绑定）",
        })
        service.complete_task(tid, result, exit_code=0)
        row = svc_db.execute(
            "SELECT status, exit_code, errors FROM agent_tasks WHERE id=?", (tid,)).fetchone()
        assert row[0] == "blocked", "账号安全拦截不得记为 completed"
        assert row[1] != 0
        errors = json.loads(row[2])
        assert any(isinstance(e, dict) and e.get("error_code") == "ACCOUNT_SECURITY_BLOCKED"
                   for e in errors)
        asb = next(e for e in errors if isinstance(e, dict)
                   and e.get("error_code") == "ACCOUNT_SECURITY_BLOCKED")
        assert asb["retryable"] is False
        assert "两步验证" in asb["action"]
        # 原结论保留在任务结果中，详情页可读
        stored = json.loads(svc_db.execute(
            "SELECT result_text FROM agent_tasks WHERE id=?", (tid,)).fetchone()[0])
        assert "已完成功能点分析" in stored["conclusion"]


# ── 5. 网关层（git_repo_api）错误体透传 ─────────────────────
class TestGatewayVcsReq:
    def test_security_400_maps_structured_detail(self, monkeypatch):
        from fastapi import HTTPException
        from src.api import git_repo_api as api
        from src.domains.mgmt.user.repo_manager import UpstreamAPIError

        class _Mod:
            API_BASE = "https://example.test/api"
            PATH_MAP = {}

            @staticmethod
            def request(method, url, token, body=None):
                raise UpstreamAPIError(
                    method, url, 400,
                    '账号安全评级不足，请完成两步验证或绑定第三方账号')

        monkeypatch.setattr(api, "_provider_module", lambda provider: _Mod)
        with pytest.raises(HTTPException) as exc:
            api._vcs_req("gitcode", "POST",
                         "https://example.test/api/repos/acme/demo/issues/1/comments",
                         "tok", {"body": "hi"})
        detail = exc.value.detail
        assert exc.value.status_code == 400
        assert detail["error_code"] == "ACCOUNT_SECURITY_BLOCKED"
        assert detail["retryable"] is False
        assert "邮箱验证" in detail["action"]
        assert "受影响账号" in detail["action"]


# ── 6. 降级发布链：机器人身份被拦截 → 换调用方身份 ─────────
class TestDegradedPublish:
    def test_bot_blocked_then_caller_token(self, monkeypatch):
        from src.domains.runtime.pipeline import event_pipeline as ep
        import src.domains.runtime.vcs.api_client as api_client

        tried = []

        class _FakeClient:
            owner = "acme"
            repo = "demo"

            def __init__(self, token):
                self.token = token

            @staticmethod
            def _generic_path(path, fallback):
                return path

            def _request(self, method, path, data=None, **kw):
                tried.append(self.token)
                if self.token == "bot-token":
                    return {"error": "HTTP 400", "status_code": 400,
                            "detail": "账号安全评级不足，请完成两步验证"}
                return {"id": 99}

        monkeypatch.setattr("src.kernel.token_service.get_bot_identity_token",
                            lambda rk: "bot-token")
        monkeypatch.setattr(api_client, "create_client",
                            lambda rk, tok: _FakeClient(tok))
        monkeypatch.setattr(ep, "_ledger_record_comment", lambda *a, **k: None)
        ok = ep._post_issue_comment_ledgered(
            "acme/demo", "1", "结论正文", "caller-token",
            repo_key="gitcode:acme/demo")
        assert ok is True
        assert tried == ["bot-token", "caller-token"]

    def test_both_identities_fail_raises(self, monkeypatch):
        """验收 5：机器人 + 调用方身份皆失败 → 抛错交由上层落 RESULT_CARD_FALLBACK。"""
        from src.domains.runtime.pipeline import event_pipeline as ep
        import src.domains.runtime.vcs.api_client as api_client

        tried = []

        class _FakeClient:
            owner = "acme"
            repo = "demo"

            def __init__(self, token):
                self.token = token

            @staticmethod
            def _generic_path(path, fallback):
                return path

            def _request(self, method, path, data=None, **kw):
                tried.append(self.token)
                return {"error": "HTTP 400", "status_code": 400,
                        "detail": "账号安全评级不足，请完成两步验证"}

        monkeypatch.setattr("src.kernel.token_service.get_bot_identity_token",
                            lambda rk: "bot-token")
        monkeypatch.setattr(api_client, "create_client",
                            lambda rk, tok: _FakeClient(tok))
        monkeypatch.setattr(ep, "_ledger_record_comment", lambda *a, **k: None)
        with pytest.raises(RuntimeError):
            ep._post_issue_comment_ledgered(
                "acme/demo", "1", "结论正文", "caller-token",
                repo_key="gitcode:acme/demo")
        assert tried == ["bot-token", "caller-token"]

    def test_fallback_record_has_event_deeplink(self, monkeypatch):
        """验收 5：两级皆失败落 RESULT_CARD_FALLBACK，event_url 用仓库深链规范。"""
        from src.domains.runtime.pipeline import event_pipeline as ep
        import src.domains.runtime.handoff_guard as hg

        captured = {}
        monkeypatch.setattr(hg, "_public_base", lambda: "https://app.example.com")
        monkeypatch.setattr(
            ep, "_append_task_error_record",
            lambda rec, *a, **k: captured.update(rec))

        ep._record_result_card_fallback(
            "结论正文", "gitcode:acme/demo", "1", "coding", "t_1", 42,
            reason="account_security_blocked",
            detail="HTTP 400 账号安全策略拦截", event_seq=42)

        assert captured["error_code"] == "RESULT_CARD_FALLBACK"
        assert captured["event_seq"] == 42
        assert captured["event_url"] == \
            "https://app.example.com/app/acme/demo/#event/42"
        assert captured["conclusion"] == "结论正文"


# ── 7. direct 双路径收尾（Issue #6026 Spec 4）────────────────
class TestDirectExecutorBlocked:
    def test_direct_marks_blocked_on_strong_phrase(self):
        from src.domains.runtime.engine.direct_executor import (
            _apply_account_security_blocked)
        result = json.dumps({
            "actions": ["回帖"],
            "conclusion": "本任务回帖失败：评论发布被账号安全策略拦截"
                          "（HTTP 400，需 2FA 或第三方绑定）",
        })
        reason, new_text = _apply_account_security_blocked(result, [], "", 7)
        assert reason and reason["error_code"] == "ACCOUNT_SECURITY_BLOCKED"
        assert new_text.startswith("⚠️")
        assert "事件 seq=7" in new_text
        assert "评论发布被账号安全策略拦截" in new_text

    def test_direct_structured_error_wins(self):
        from src.domains.runtime.engine.direct_executor import (
            _apply_account_security_blocked)
        errors = [{"error_code": "ACCOUNT_SECURITY_BLOCKED",
                   "message": "上游 400", "account": "bot_acct"}]
        reason, new_text = _apply_account_security_blocked(
            "任务完成", errors, "", 3)
        assert reason and reason["account"] == "bot_acct"
        assert "事件 seq=3" in new_text

    def test_direct_discussion_not_blocked(self):
        from src.domains.runtime.engine.direct_executor import (
            _apply_account_security_blocked)
        text = "账号安全策略拦截已结构化（ACCOUNT_SECURITY_BLOCKED），任务终态 blocked"
        reason, new_text = _apply_account_security_blocked(text, [], "", 1)
        assert reason is None
        assert new_text == text

    def test_direct_success_text_quoting_phrase_not_blocked(self):
        """验收 2 回归：direct 收尾遇到「已修复 + 引用强句式」成功文本不得置 blocked。"""
        from src.domains.runtime.engine.direct_executor import (
            _apply_account_security_blocked)
        text = ("已修复：评论被账号安全策略拦截时任务终态改为 blocked"
                "（本任务自身回帖正常，已成功发布）。")
        reason, new_text = _apply_account_security_blocked(text, [], "", 2)
        assert reason is None
        assert new_text == text


# ── 8. dashboard i18n 合并（Standards 2）────────────────────
class TestDashboardI18n:
    def test_error_and_errors_keys_both_read(self, monkeypatch):
        from src.domains.insight.routes import dashboard
        monkeypatch.setattr(dashboard, "_ERROR_CODE_I18N_CACHE", None)
        table = dashboard._load_error_code_i18n()
        zh = table.get("zh", {})
        # 既有单数 error 块 ~47 个码与新文案都必须可读（不能因复数块非空被短路）
        assert "ACCOUNT_DEACTIVATED" in zh
        assert "ACCOUNT_SECURITY_BLOCKED" in zh


# ── 9. dashboard error_code_counts 聚合（验收 5）────────────
class TestDashboardErrorCodeCounts:
    def test_failed_tasks_aggregated_by_error_code(self, monkeypatch):
        """失败任务 errors 按 error_code 聚合，供看板直接消费。"""
        from src.domains.insight.routes import dashboard
        from src.domains.runtime import public as rt_public

        def _row(tid, errors_json, exit_code=1):
            return (tid, "coding", "rt-1", "2026-12-06T00:00:00Z",
                    "2026-12-06T00:05:00Z", "owner/repo", "6026", 1,
                    "结果正文", exit_code, errors_json, "{}")

        rows = [
            _row(1, json.dumps([
                {"error_code": "ACCOUNT_SECURITY_BLOCKED", "message": "拦截"},
                {"error_code": "ACCOUNT_SECURITY_BLOCKED", "message": "拦截"},
            ])),
            _row(2, json.dumps([{"error_code": "ACCOUNT_DEACTIVATED",
                                 "message": "停用"}])),
            _row(3, json.dumps(["纯文本错误，无 error_code"])),
        ]
        monkeypatch.setattr(rt_public, "dashboard_failed_tasks",
                            lambda *a, **kw: rows, raising=False)
        resp = dashboard.get_ops_overview(
            repo="", user={"id": 1, "username": "admin", "org_id": 0,
                           "role": "admin"})
        counts = resp["tasks"]["error_code_counts"]
        assert counts["ACCOUNT_SECURITY_BLOCKED"] == 2
        assert counts["ACCOUNT_DEACTIVATED"] == 1


# ── 10. token_resolver 回帖真实 bool（行为变更登记）──────────
class TestProviderPostBool:
    def test_provider_result_bool_propagated(self, monkeypatch):
        """_post_comment_via_provider 返回底层回帖真实结果（不再恒 True）。

        登记：跳过回帖（无结论/场景推荐）→ False，触发上游降级链继续换身份；
        真正发帖成功 → True。旧实现恒 True 会让降级链误以为送达。
        """
        from src.kernel import token_resolver
        monkeypatch.setattr("src.kernel.repo_key.from_repo_key",
                            lambda rk: "owner/repo", raising=False)

        class _P:
            provider_name = "gitcode"

        monkeypatch.setattr("src.kernel.ports.pipeline._post_result_to_issue",
                            lambda *a, **kw: False, raising=False)
        assert token_resolver._post_comment_via_provider(
            _P(), "gitcode:owner/repo", "1", "body", "tok") is False
        monkeypatch.setattr("src.kernel.ports.pipeline._post_result_to_issue",
                            lambda *a, **kw: True, raising=False)
        assert token_resolver._post_comment_via_provider(
            _P(), "gitcode:owner/repo", "1", "body", "tok") is True
