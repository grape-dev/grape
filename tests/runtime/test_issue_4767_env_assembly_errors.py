"""Issue #4767：env 组装（LLM 凭据注入）异常处理拆分。

覆盖（对应 AC1–AC4）：
- AC1：组装异常时结构化记录含 task_id + 异常类名 + 子阶段（log.error +
  report_messages 落 task_messages，可按 task_id 检索）；
- AC2：返回 error_code 可区分 LLM_CRED_MISSING 与 ENV_ASSEMBLY_*；
  error_code 随 fail 上报回填 worker 终态 task_errors / failure_info；
- AC3：真缺凭据路径用户文案与行为不变（仅新增 error_code 字段）；
- AC4：断言不依赖具体异常文案（不匹配整段 message，只断言关键结构字段）。
"""
import hashlib
import json
import os
import sqlite3
import sys
import uuid
from unittest.mock import patch

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine.service import enqueue_task, fail_task
from src.kernel.session_manager import db, db_lock


def _seed_session_and_runtime(repo_key="gitcode:issue4767/r", agent_type="coding"):
    with db_lock:
        c = db.cursor()
        sid = "i4767sess-%s" % uuid.uuid4().hex[:8]
        c.execute(
            "INSERT OR REPLACE INTO devops_agent_session (id, repo_key, agent_type, status, skill) "
            "VALUES (?,?,?,?,'i4767skill')",
            (sid, repo_key, agent_type, "idle"))
        # #4422 在同 PR 后期给 runtime_task_env 挂了 ensure_task_access 凭据归属闸
        # （runtime 锚：agent_runtimes.credential_id == 调用 credential_id）。
        # 本套用例写得更早、调用侧固定 credential_id=1，必须同步播种 id=1 的
        # runtime_credentials 行并把 runtime 行锚到它，否则 fail-closed 404
        # （credential_not_found），组装分支根本走不到。
        c.execute(
            "INSERT OR IGNORE INTO runtime_credentials (id, token_hash, name, scope, owner_name, owner_id) "
            "VALUES (1, ?, 'i4767cred', 'global', '', '')",
            (hashlib.sha256(b"i4767-seed").hexdigest(),))
        name = "i4767rt-%s" % uuid.uuid4().hex[:6]
        c.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, installed, healthy, status, scope, owner_id) "
            "VALUES (?,?,'1',1,1,'online','global','')", (name, name))
        rid = c.lastrowid
        db.commit()
    return sid, rid


def _new_task(repo_key="gitcode:issue4767/r", agent_type="coding", user_id=0,
              status="queued"):
    """建任务；status="running" 模拟 worker 已 claim（fail 上报的真实前置状态）。

    fail_task 对 queued 任务有 #4888 迟到上报幂等保护（queued 非终态，不得被
    迟到的 worker failed 上报覆写），因此验证失败回填必须先把任务推进到 running。
    """
    sid, rid = _seed_session_and_runtime(repo_key, agent_type)
    tid = enqueue_task(
        agent_session_id=sid, runtime_id=rid, prompt="p", cwd=".",
        event_type="test", account="", user_id=user_id,
        repo_key=repo_key, agent_type=agent_type, skill="i4767skill",
    )
    if status != "queued":
        with db_lock:
            db.cursor().execute("UPDATE agent_tasks SET status=? WHERE id=?", (status, tid))
            db.commit()
    return tid


def _cleanup(task_ids):
    with db_lock:
        c = db.cursor()
        for tid in task_ids:
            c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            c.execute("DELETE FROM task_messages WHERE task_id=?", (tid,))
        # 同步清掉播种凭据（name 兜底防误删他用例同 id 行）
        c.execute("DELETE FROM runtime_credentials WHERE id=1 AND name='i4767cred'")
        db.commit()


# runtime_task_env 现走 select_llm_cred_ex（返回 (row, source)），patch 目标必须同步。
SELECTOR = "src.domains.runtime.agents.sandbox.llm_cred_selector.select_llm_cred_ex"


class TestEnvAssemblyInternalError:
    """AC1/AC2：非 db-lock 组装异常 → env_error + ENV_ASSEMBLY_INTERNAL。"""

    def test_internal_error_returns_env_error_code_and_structured_record(self, monkeypatch):
        from src.domains.runtime.routes.runtime import runtime_task_env, ENV_ASSEMBLY_INTERNAL
        tid = _new_task()
        try:
            with patch(SELECTOR, side_effect=ValueError("boom-i4767")) as _sel, \
                 patch("src.domains.runtime.engine.service.report_messages") as _rep:
                got = runtime_task_env(tid, credential_id=1)
            # AC2：error_code 语义拆分
            assert got.get("llm_cred_missing") is True
            assert got.get("llm_cred_source") == "env_error"
            assert got.get("env_error") is True
            assert got.get("error_code") == ENV_ASSEMBLY_INTERNAL
            # AC3（反证）：用户文案不再伪装成「凭据不可读/缺失指引」
            assert "缺少 LLM 凭据" not in got.get("llm_cred_hint", "")
            assert _sel.call_count == 1  # INTERNAL 不重试，快速失败
            # AC1：结构化记录含 task_id + 异常类名 + 子阶段
            assert _rep.call_count >= 1
            _data = str(_rep.call_args)
            assert tid in _data
            assert "ValueError" in _data
            assert "select_llm_cred" in _data
            assert ENV_ASSEMBLY_INTERNAL in _data
        finally:
            _cleanup([tid])


class TestEnvAssemblyDbLock:
    """AC2：db_lock 超时 → ENV_ASSEMBLY_DB_LOCK + 一次短退避重试。"""

    def test_db_lock_retry_then_fail(self, monkeypatch):
        from src.domains.runtime.routes.runtime import runtime_task_env, ENV_ASSEMBLY_DB_LOCK
        monkeypatch.setenv("GRAPE_ENV_ASSEMBLY_RETRY_BACKOFF_SECONDS", "0")
        tid = _new_task()
        try:
            _lock_err = sqlite3.OperationalError("database is locked")
            with patch(SELECTOR, side_effect=[_lock_err, sqlite3.OperationalError("database is locked")]) as _sel:
                got = runtime_task_env(tid, credential_id=1)
            assert got.get("env_error") is True
            assert got.get("error_code") == ENV_ASSEMBLY_DB_LOCK
            assert _sel.call_count == 2  # 一次短退避重试后再判失败
        finally:
            _cleanup([tid])

    def test_db_lock_retry_recovers(self, monkeypatch):
        """瞬态 db lock 重试成功 → 就地消化，env 正常返回（不判 failed）。"""
        from src.domains.runtime.routes.runtime import runtime_task_env
        monkeypatch.setenv("GRAPE_ENV_ASSEMBLY_RETRY_BACKOFF_SECONDS", "0")
        tid = _new_task()
        try:
            with patch(SELECTOR, side_effect=[sqlite3.OperationalError("database is locked"),
                                              (("openai", "sk-i4767", "", "m1"), "user")]) as _sel:
                got = runtime_task_env(tid, credential_id=1)
            assert "llm_cred_missing" not in got
            assert got["env"].get("_LLM_API_KEY") == "sk-i4767"
            assert _sel.call_count == 2
        finally:
            _cleanup([tid])

    def test_mysql_lock_wait_timeout_also_classified_db_lock(self):
        from src.domains.runtime.routes.runtime import (
            _classify_env_assembly_exc, ENV_ASSEMBLY_DB_LOCK, ENV_ASSEMBLY_INTERNAL)
        assert _classify_env_assembly_exc(
            sqlite3.OperationalError("database table is locked")) == ENV_ASSEMBLY_DB_LOCK
        assert _classify_env_assembly_exc(
            RuntimeError("Lock wait timeout exceeded")) == ENV_ASSEMBLY_DB_LOCK
        assert _classify_env_assembly_exc(ValueError("x")) == ENV_ASSEMBLY_INTERNAL


class TestTrueMissingCredPathUnchanged:
    """AC3：真缺凭据路径（source=user/repo）用户文案与行为不变。"""

    def test_missing_cred_payload_keeps_hint_and_adds_error_code(self):
        from src.domains.runtime.routes.runtime import runtime_task_env, LLM_CRED_MISSING
        tid = _new_task()
        try:
            with patch(SELECTOR, return_value=(None, "")):
                got = runtime_task_env(tid, credential_id=1)
            assert got.get("llm_cred_missing") is True
            assert got.get("llm_cred_source") == "user"
            assert got.get("error_code") == LLM_CRED_MISSING
            assert "env_error" not in got
            # 文案与行为不变：仍是指引 hint（AC3）
            assert got.get("llm_cred_hint", "").startswith("缺少 LLM 凭据：该任务使用")
            assert "请在【" in got.get("llm_cred_hint", "")
        finally:
            _cleanup([tid])


class TestErrorCodeBackfillOnFail:
    """AC2：error_code 回填 worker 终态 task_errors / failure_info。"""

    def test_fail_task_writes_error_code_into_task_errors(self):
        tid = _new_task(status="running")
        try:
            fail_task(tid, "任务环境准备失败（LLM 凭据注入阶段），请查看平台日志后重试",
                      exit_code=-1, error_code="ENV_ASSEMBLY_INTERNAL")
            with db_lock:
                row = db.cursor().execute(
                    "SELECT status, errors FROM agent_tasks WHERE id=?", (tid,)).fetchone()
            assert row and row[0] == "failed"
            entries = json.loads(row[1] or "[]")
            assert any(isinstance(e, dict) and e.get("error_code") == "ENV_ASSEMBLY_INTERNAL"
                       for e in entries)
        finally:
            _cleanup([tid])

    def test_fail_task_without_error_code_keeps_legacy_text_errors(self):
        tid = _new_task(status="running")
        try:
            fail_task(tid, "plain failure text i4767", exit_code=-1)
            with db_lock:
                row = db.cursor().execute(
                    "SELECT errors FROM agent_tasks WHERE id=?", (tid,)).fetchone()
            entries = json.loads(row[0] or "[]")
            assert "plain failure text i4767" in entries
        finally:
            _cleanup([tid])


class TestFailureInfoErrorCodeRoundtrip:
    """AC2：failure_info 构造/解析/收尾链路保留 error_code（events detail 可区分）。"""

    def test_build_parse_finalize_preserve_error_code(self):
        from src.domains.runtime.agents.failure_info import (
            build_failure_info, parse_failure_info, finalize_failure_info,
            failure_info_json)
        info = build_failure_info(error_type="EnvAssemblyError", phase="execution",
                                  message="m", error_code="ENV_ASSEMBLY_DB_LOCK")
        assert info["error_code"] == "ENV_ASSEMBLY_DB_LOCK"
        parsed = parse_failure_info(failure_info_json(info))
        assert parsed.get("error_code") == "ENV_ASSEMBLY_DB_LOCK"
        finalized = finalize_failure_info(info, result="r", exit_code=-1)
        assert finalized.get("error_code") == "ENV_ASSEMBLY_DB_LOCK"

    def test_without_error_code_keys_unchanged(self):
        from src.domains.runtime.agents.failure_info import build_failure_info
        info = build_failure_info(error_type="TimeoutError", phase="timeout", message="m")
        assert "error_code" not in info


class TestEnvAssemblyDiagnosticsWiring:
    """合并 #4783 后的回归守卫：子阶段透传 + 列探测空结果不落缓存。"""

    def test_get_task_env_full_passes_env_assembly_stage(self):
        from src.domains.runtime.engine.client import RuntimeClient

        class _Stub:
            data = {"env": {"X": "1"}, "llm_cred_missing": True,
                    "llm_cred_source": "env_error", "env_error": True,
                    "error_code": "ENV_ASSEMBLY_DB_LOCK",
                    "env_assembly_stage": "select_llm_cred",
                    "llm_cred_hint": "hint"}

            async def _request(self, method, path, retries=0, body=None):
                return self.data

        out = __import__("asyncio").run(RuntimeClient.get_task_env_full(_Stub(), "t1"))
        assert out["env_assembly_stage"] == "select_llm_cred"
        assert out["error_code"] == "ENV_ASSEMBLY_DB_LOCK"

    def test_empty_table_column_probe_not_cached(self, monkeypatch):
        from src.domains.runtime.engine import service as svc

        class _Cur:
            def execute(self, sql, params=()):
                raise RuntimeError("probe connection unavailable")

            def fetchall(self):
                return []

        class _Db:
            def cursor(self):
                return _Cur()

        monkeypatch.setattr(svc, "_rt_db", _Db())
        monkeypatch.setattr(svc, "_TABLE_COLS_CACHE", {})
        monkeypatch.setattr(svc, "_TABLE_COLS_CACHE_DB_ID", None)
        assert svc._table_columns("agent_tasks") == set()
        assert "agent_tasks" not in svc._TABLE_COLS_CACHE
