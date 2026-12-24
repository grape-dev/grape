import inspect

import pytest

from src.domains.runtime.engine import cloud_worker as cw
from src.domains.runtime.routes import runtime as rt


def _cw_src() -> str:
    return inspect.getsource(cw._cloud_execute_task)


def _rt_src() -> str:
    return inspect.getsource(rt.runtime_task_env)



def test_worker_no_longer_issues_or_swaps_token():
    src = _cw_src()
    assert "issue_proxy_token" not in src, "签发已前移服务端——worker 不得再签发"
    assert "apply_broker_env" not in src, "换票已前移服务端——worker 不得再换票"
    assert "GRAPE_LLM_BROKER_ENABLED" in src, "防御层标记键必须在（服务端声明+worker 校验）"


def test_worker_defense_layer_fail_closed_shape():
    src = _cw_src()
    i_flag = src.index("GRAPE_LLM_BROKER_ENABLED")
    i_next = src.index("_main_loop = asyncio.get_running_loop()", i_flag)
    seg = src[i_flag:i_next]
    assert "is_ticket(" in seg, "票据形态判定必须引用 token 模块单一权威（D14），不得写字面量前缀"
    assert '"_error"' in seg and '"sandbox_id": ""' in seg, \
        "见真实 key + 服务端声明 on → 必须 fail-closed 返回 _error，不建箱"


def test_worker_defense_before_prepare():
    src = _cw_src()
    i_flag = src.index("GRAPE_LLM_BROKER_ENABLED")
    i_prepare = src.index("sandbox_manager.prepare")
    assert i_flag < i_prepare, "防御层在 prepare 之前——坏形态不得落进沙箱"


def test_token_revoked_on_both_exit_paths():
    src = _cw_src()
    assert src.count("revoke_proxy_token") >= 2, "prepare 失败与收尾两路径都要吊销票据"
    assert "_aio.shield(_services.revoke_proxy_token" in src, \
        "收尾吊销必须在 aio.shield 内——取消竞态不得跳过吊销"


def test_runtime_task_env_applies_broker_after_cred_assembly():
    src = _rt_src()
    i_assemble = src.index("_assemble_llm_credentials(env, task_id")
    i_broker = src.index("_apply_broker_token_server_side(env, task_id")
    assert i_assemble < i_broker, "换票在凭据组装之后（真实 key 注入 env 后立即换掉）"



@pytest.fixture()
def _server_env(monkeypatch):
    monkeypatch.setenv("GRAPE_LLM_BROKER", "on")
    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", "unit-secret")
    rows = {}

    def _upsert(row_id, task_id, token_hash, backend_name, expires_at):
        rows[token_hash] = (task_id, backend_name, expires_at)

    def _row(token_hash):
        return rows.get(token_hash)

    def _purge(task_id):
        n = 0
        for h in [h for h, r in rows.items() if r[0] == task_id]:
            del rows[h]
            n += 1
        return n

    import src.domains.mgmt.public as mg
    monkeypatch.setattr(mg, "upsert_task_proxy_token", _upsert)
    monkeypatch.setattr(mg, "task_proxy_token_row", _row)
    monkeypatch.setattr(mg, "purge_task_proxy_tokens", _purge)
    return rows


def test_server_side_swap_key_for_token(_server_env):
    env = {"_LLM_API_KEY": "sk-REAL", "_LLM_BASE_URL": "https://api.deepseek.com/v1",
           "GRAPE_SERVER_URL": "https://g.example.com"}
    assert rt._apply_broker_token_server_side(env, "task-A", "hermes") is True
    assert env["_LLM_API_KEY"].startswith("tkh1."), "worker 拿到的必须是票据形态"
    assert env["_LLM_BASE_URL"] == "https://g.example.com/api/llm-proxy/t1/task-A"
    assert env["GRAPE_LLM_BROKER_ENABLED"] == "1"
    assert "sk-REAL" not in env.values(), "真实 key 不得残留在下发 env 的任何字段"


def test_server_side_off_is_noop(monkeypatch):
    monkeypatch.setenv("GRAPE_LLM_BROKER", "off")
    env = {"_LLM_API_KEY": "sk-REAL", "GRAPE_SERVER_URL": "https://g.example.com"}
    assert rt._apply_broker_token_server_side(env, "task-B", "hermes") is False
    assert env["_LLM_API_KEY"] == "sk-REAL"
    assert "GRAPE_LLM_BROKER_ENABLED" not in env


def test_server_side_issue_failure_fails_closed(_server_env, monkeypatch):
    from src.domains.runtime.agents.sandbox import token as tk
    def _boom(task_id, backend_name):
        raise tk.TokenIssueError("db down")
    monkeypatch.setattr(tk, "issue_proxy_token", _boom)
    env = {"_LLM_API_KEY": "sk-REAL", "GRAPE_SERVER_URL": "https://g.example.com"}
    assert rt._apply_broker_token_server_side(env, "task-C", "hermes") is False
    assert env["_LLM_API_KEY"] == "sk-REAL"


def test_server_side_no_cred_is_noop(_server_env):
    env = {"GRAPE_SERVER_URL": "https://g.example.com"}
    assert rt._apply_broker_token_server_side(env, "task-D", "hermes") is False


def test_server_side_server_url_fallback(monkeypatch, _server_env):
    monkeypatch.setattr(rt, "log", type("L", (), {"error": lambda *a, **k: None,
                                                  "info": lambda *a, **k: None})())
    import src.kernel.prompt_builder as pb
    monkeypatch.setattr(pb, "resolve_task_server_env",
                        lambda runtime_id=0: {"GRAPE_SERVER_URL": "https://fallback.example.com"})
    env = {"_LLM_API_KEY": "sk-REAL"}
    assert rt._apply_broker_token_server_side(env, "task-E", "hermes") is True
    assert env["_LLM_BASE_URL"].startswith("https://fallback.example.com/api/llm-proxy/t1/task-E")


def test_worker_rebases_broker_base_to_reachable_entry():
    src = _cw_src()
    assert "rebase_broker_url" in src, "worker 侧必须重写中转基址"
    i_rebase = src.index("rebase_broker_url")
    i_prepare = src.index("sandbox_manager.prepare")
    assert i_rebase < i_prepare, "重写必须发生在建箱（配置下发）之前"


def test_worker_forwards_broker_marker_from_task_env():
    src = _cw_src()
    assert 'task_env.get("GRAPE_LLM_BROKER_ENABLED")' in src, \
        "task_env 里的 broker 标记必须转发进 env"


def test_worker_rebase_predicate_on_ticket_shape_not_env_flag():
    src = _cw_src()
    i = src.index("rebase_broker_url")
    seg = src[max(0, i - 700):i]
    assert "is_ticket" in seg, "重写必须由票据形态触发（env 标记走 task_env 通道，可能未到）"


def test_worker_is_ticket_import_precedes_fail_closed_branch():
    src = _cw_src()
    assert "\n    from src.domains.runtime.agents.sandbox.token import is_ticket" in src, \
        "is_ticket 必须以函数体顶层缩进无条件导入（不在 if 分支内）"
    i_import = src.index("import is_ticket as _is_ticket")
    i_use = src.index("not _is_ticket")
    assert i_import < i_use, \
        "is_ticket 导入必须在防御分支引用点之前（空 base URL 路径不得 UnboundLocalError）"
    seg = src[i_use:src.index("_main_loop = asyncio.get_running_loop()", i_use)]
    assert "import is_ticket" not in seg, "防御段内不得重复导入"


def test_llm_broker_log_url_stays_out_of_realtime_detail():
    src = _cw_src()
    i = src.index('await _log("llm_broker"')
    call = src[i:src.index(")", i) + 1]
    assert 'f"url={_broker_shape}"' in call, \
        "实时日志 detail 必须是形态占位（proxy/direct），不得插值 URL"
    assert "_llm_url" not in call.split("journal_detail")[0], \
        "实时日志 detail 不得引用 _llm_url"
    assert "journal_detail=f\"url={_llm_url or 'direct'}\"" in call, \
        "完整 URL 必须只走 journal_detail（worker 主机侧排障来源）"
    assert '"proxy" if _broker_enabled_flag else "direct"' in src, \
        "占位判据用换票标记（与票格式版本解耦）"


def test_llm_proxy_remediation_anchors():
    import inspect
    from src.domains.runtime.routes import llm_broker_control, llm_proxy
    from src.domains.runtime import llm_broker_revocations as rev

    src = inspect.getsource(llm_proxy)
    assert "_usage_buf: \"OrderedDict[str, list]\"" in src, "meter 桶必须按任务分桶（CS7-10）"
    assert "_usage_queue" in src and "_meter_worker" in src, "投递必须走专职线程（CS4-09）"
    assert "asyncio.wait({_acq}, timeout=0)" in src, "并发上限必须 try-acquire（CS7-10）"
    assert "wait_for(_SEMAPHORE.acquire(), timeout=0)" not in src, \
        "wait_for(timeout=0) 会先取消内层任务——空信号量也恒 429（实测）"
    assert "except (asyncio.CancelledError, GeneratorExit):" in src, \
        "client_aborted 必须真实检测消费方断开（CS2-04）"
    assert "_ticket_fp_current" not in src, "恒假命中判据已删（CS4-06）"

    ctl_src = inspect.getsource(llm_broker_control.ctrl_resolve)
    assert "task_proxy_token_count" not in ctl_src, \
        "ensure_table 恒 True——名单缺表回落分支是死代码（CS1-17）"

    rev_src = inspect.getsource(rev.is_revoked)
    assert "WHERE id=?" in rev_src and "_ROW_ID" in rev_src, \
        "吊销判定必须按主键查（写键 llm-broker-revocations:<task_id>，CS4-17）"
    for fn in (rev.revoke_task, rev.is_revoked, rev.clear_task):
        assert "%s" not in inspect.getsource(fn), "占位符必须是 ?（经 translate_sql 翻译）"


def test_pyroscope_dependency_declared_and_importable():
    import subprocess, sys, pathlib
    root = pathlib.Path(__file__).resolve().parents[2]
    declared = []
    for f in ("requirements.txt", "requirements-local.txt", "pyproject.toml"):
        p = root / f
        if p.exists() and "pyroscope" in p.read_text():
            declared.append(f)
    assert declared, "pyroscope-io 必须在依赖清单中声明"
    for f in declared:
        text = (pathlib.Path(__file__).resolve().parents[2] / f).read_text()
        assert "pyroscope-io>=2.0; python_version" in text or \
            'pyroscope-io>=2.0;python_version' in text.replace(" ", ""), \
            f"{f} 必须带 python_version>=3.11 环境标记（2.x 无 3.10 轮子，裸下限会打崩 3.10 安装面）"
    r = subprocess.run(
        [sys.executable, "-c", "import pyroscope; assert callable(pyroscope.configure)"],
        capture_output=True, text=True)
    assert r.returncode == 0, f"SDK 不可导入或 configure 不可调用（部署态 profile 恒空）: {r.stderr[:120]}"


def test_ticket_prefix_version_bump_keeps_worker_recognition(monkeypatch):
    from src.domains.runtime.agents.sandbox import token as token_mod

    src = _cw_src()
    assert '"tkh1"' not in src, "cloud_worker 不得字面量实现票据前缀判定（D14 单一权威）"

    monkeypatch.setattr(token_mod, "_TOKEN_PREFIX", "tkh2")
    assert token_mod.is_ticket("tkh2.b64.backend.123.sig"), "换版本后新票必须仍被识别"
    assert not token_mod.is_ticket("tkh1.b64.backend.123.sig"), "旧前缀不得误判为新票"
    assert not token_mod.is_ticket(""), "空值不是票据"
    assert not token_mod.is_ticket("raw-key"), "原始 key 不是票据"


def test_revocations_purge_cutoff_is_app_side_utc(monkeypatch):
    import sqlite3
    import threading
    import time as _time
    from src.domains.runtime import llm_broker_revocations as rev

    class _CountingLock:
        def __init__(self):
            self._l = threading.Lock()
            self.acquires = 0
        def acquire(self, *a, **kw):
            self.acquires += 1
            return self._l.acquire(*a, **kw)
        def release(self):
            return self._l.release()
        def __enter__(self):
            self.acquire()
            return self._l
        def __exit__(self, *exc):
            self._l.release()

    def _stamp(days_ago):
        return _time.strftime("%Y-%m-%d %H:%M:%S",
                              _time.gmtime(_time.time() - days_ago * 86400))

    conn = sqlite3.connect(":memory:")
    conn.execute(rev.DDL)
    ins = f"INSERT INTO {rev.TABLE} (id, task_id, revoked_at) VALUES (?,?,?)"
    conn.execute(ins, (rev._ROW_ID + ":old", "old", _stamp(8)))
    conn.execute(ins, (rev._ROW_ID + ":fresh", "fresh", _stamp(6)))
    conn.commit()

    lock = _CountingLock()
    monkeypatch.setattr(rev, "_pair", lambda: (conn, lock))
    assert rev.purge_old_rows(keep_days=7, batch=1) == 1, "8d 超期行必须被删"
    left = conn.execute(f"SELECT task_id FROM {rev.TABLE}").fetchall()
    assert left == [("fresh",)], "6d 行必须保留"
    assert lock.acquires >= 2, f"锁必须按批持有（F5）：batch=1 一行应至少 acquire 2 次，实际 {lock.acquires}"
    assert rev.purge_old_rows(keep_days=7) == 0, "幂等：无超期行时零删除"

    from src.kernel.mysql_compat import translate_sql
    translated = translate_sql(
        f"SELECT id FROM {rev.TABLE} WHERE revoked_at != '' AND revoked_at < ? "
        f"ORDER BY revoked_at, id LIMIT ?")
    assert "datetime(" not in translated, \
        "purge 判定走 `?` 参数，翻译后不得含 SQLite 私有 datetime 变体（B1）"

def test_revocations_write_side_is_app_utc():
    import sqlite3
    import time as _time
    from src.domains.runtime import llm_broker_revocations as rev

    import inspect
    src_text = inspect.getsource(rev.revoke_task)
    body = src_text.split('"""', 2)[2] if src_text.count('"""') >= 2 else src_text
    assert "datetime(" not in body, \
        "revoke 写入不得用 DB 侧时间函数（MySQL 翻译为本地 NOW()，时区口径分裂）"
    assert "VALUES (?, ?, ?)" in body, "revoked_at 必须显式 `?` 参数传入"

    conn = sqlite3.connect(":memory:")
    conn.execute(rev.DDL)
    import threading as _threading
    _lk = _threading.Lock()
    import unittest.mock as _mock
    with _mock.patch.object(rev, "_pair", return_value=(conn, _lk)), \
         _mock.patch("src.domains.insight.observability.broker_ctrl_audit.safe_record"):
        rev.revoke_task("tz_probe_task")
    (ts,) = conn.execute(
        f"SELECT revoked_at FROM {rev.TABLE} WHERE task_id='tz_probe_task'").fetchone()
    import calendar as _calendar
    written = _calendar.timegm(_time.strptime(ts, "%Y-%m-%d %H:%M:%S"))
    assert abs(written - _time.time()) <= 120, \
        f"revoked_at 必须与应用层 gmtime UTC 同口径（±120s 容差）：{ts}"
    sql_lines = [l for l in inspect.getsource(rev.purge_old_rows).splitlines()
                 if "revoked_at <" in l]
    assert sql_lines and all("datetime(" not in l for l in sql_lines), \
        "purge 判定 SQL 不得含 SQLite 私有 datetime 变体（B1）"


def test_ctrl_audit_purge_lock_is_per_batch():
    import sqlite3
    import threading
    from src.domains.insight.observability import broker_ctrl_audit as audit

    class _CountingLock:
        def __init__(self):
            self._l = threading.Lock()
            self.acquires = 0
        def acquire(self, *a, **kw):
            self.acquires += 1
            return self._l.acquire(*a, **kw)
        def release(self):
            return self._l.release()
        def __enter__(self):
            self.acquire()
            return self._l
        def __exit__(self, *exc):
            self._l.release()

    import time as _time
    from src.domains.insight.schema_ddl import _OBS_BROKER_CTRL_DDL
    conn = sqlite3.connect(":memory:")
    conn.execute(_OBS_BROKER_CTRL_DDL)
    ins = f"INSERT INTO {audit.TABLE} (id, task_id, ts) VALUES (?,?,?)"
    conn.execute(ins, ("a", "t", _time.strftime("%Y-%m-%d %H:%M:%S",
                                                 _time.localtime(_time.time() - 40 * 86400))))
    conn.execute(ins, ("b", "t", _time.strftime("%Y-%m-%d %H:%M:%S",
                                                 _time.localtime(_time.time() - 39 * 86400))))
    conn.commit()

    lock = _CountingLock()
    import unittest.mock as _mock
    with _mock.patch("src.kernel.owner_db.db_pair", return_value=(conn, lock)):
        deleted = audit.purge_old_rows(keep_days=30, batch=1)
    assert deleted == 2, "40d/39d 两行都超期（keep_days=30）"
    assert lock.acquires >= 3, \
        f"锁必须按批持有：batch=1 两行至少 acquire 3 次（2 删除批+收尾批），实际 {lock.acquires}"
