"""cloud_worker LLM broker 接线守卫（§6.4.5 换票前移服务端后重写，2026-12-05）。

信任链（演进文档 2026-11-27 §6.4.5，2026-12-04 裁定）：
- 签发+换票在服务端 `runtime_task_env`（runtime.py `_apply_broker_token_server_side`），
  worker 拿到的 env 里 `_LLM_API_KEY` 从一开始就是票据形态（tkh1.*）；
- cloud_worker 只剩防御层：env 带 GRAPE_LLM_BROKER_ENABLED=1 却见真实 key → fail-closed；
- 吊销：worker 收尾两路径（prepare 失败 + shielded cleanup）仍吊销票据。

源级断言沿用仓内 inspect.getsource 守卫模式（test_issue_4449/4453 同款）；
服务端换票的行为级断言直接驱动 `_apply_broker_token_server_side`。
"""
import inspect

import pytest

from src.domains.runtime.engine import cloud_worker as cw
from src.domains.runtime.routes import runtime as rt


def _cw_src() -> str:
    return inspect.getsource(cw._cloud_execute_task)


def _rt_src() -> str:
    return inspect.getsource(rt.runtime_task_env)


# ===== worker 侧：签发/换票已删，防御层与吊销在 =====

def test_worker_no_longer_issues_or_swaps_token():
    src = _cw_src()
    assert "issue_proxy_token" not in src, "签发已前移服务端——worker 不得再签发"
    assert "apply_broker_env" not in src, "换票已前移服务端——worker 不得再换票"
    assert "GRAPE_LLM_BROKER_ENABLED" in src, "防御层标记键必须在（服务端声明+worker 校验）"


def test_worker_defense_layer_fail_closed_shape():
    src = _cw_src()
    i_flag = src.index("GRAPE_LLM_BROKER_ENABLED")
    # 段界不依赖注释（上游已清理说明性注释），取防御段之后稳定出现的代码锚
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


# ===== 服务端换票行为级 =====

@pytest.fixture()
def _server_env(monkeypatch):
    """随机串方案：形态权威 stub 在 resolve_target（embedded），签发 stub 在
    llm_broker_tokens.issue_token（内存映射，spec §C S2）。"""
    import src.domains.runtime.llm_broker_settings as lbs
    monkeypatch.setattr(lbs, "resolve_target",
                        lambda server_url: ("embedded", server_url or "", ""))
    rows = {}

    def _issue(task_id, backend):
        tok = f"rt-{len(rows):04d}-{task_id}"
        rows[tok] = (task_id, backend)
        return tok

    from src.domains.runtime import llm_broker_tokens as _tokens
    monkeypatch.setattr(_tokens, "issue_token", _issue)
    return rows


def test_server_side_swap_key_for_token(_server_env):
    env = {"_LLM_API_KEY": "sk-REAL", "_LLM_BASE_URL": "https://api.deepseek.com/v1",
           "GRAPE_SERVER_URL": "https://g.example.com"}
    assert rt._apply_broker_token_server_side(env, "task-A", "hermes") is True
    assert not env["_LLM_API_KEY"].startswith("tkh1."), "随机串无结构前缀（spec §C）"
    assert env["_LLM_BASE_URL"] == "https://g.example.com/api/llm-proxy/t1/task-A/v1"
    assert env["GRAPE_LLM_BROKER_ENABLED"] == "1"
    assert "sk-REAL" not in env.values(), "真实 key 不得残留在下发 env 的任何字段"


def test_server_side_off_is_noop(monkeypatch):
    """DB 三态 off=直连：apply 返回 True 且 key 原样透传（不换票、不打标记）。"""
    import src.domains.runtime.llm_broker_settings as lbs
    monkeypatch.setattr(lbs, "resolve_target", lambda _u: ("off", "", "off"))
    env = {"_LLM_API_KEY": "sk-REAL", "GRAPE_SERVER_URL": "https://g.example.com"}
    assert rt._apply_broker_token_server_side(env, "task-B", "hermes") is True
    assert env["_LLM_API_KEY"] == "sk-REAL"  # 直连模式零变化
    assert "GRAPE_LLM_BROKER_ENABLED" not in env


def test_server_side_issue_failure_fails_closed(_server_env, monkeypatch):
    """签发失败（DB 落行异常）→ 返回 False（调用方 runtime_task_env 转 env_error，不下发真实 key）。"""
    from src.domains.runtime import llm_broker_tokens as _tokens
    def _boom(task_id, backend):
        raise RuntimeError("db down")
    monkeypatch.setattr(_tokens, "issue_token", _boom)
    env = {"_LLM_API_KEY": "sk-REAL", "GRAPE_SERVER_URL": "https://g.example.com"}
    assert rt._apply_broker_token_server_side(env, "task-C", "hermes") is False
    assert env["_LLM_API_KEY"] == "sk-REAL"  # 未换——runtime_task_env 走 env_error 分支不下发


def test_server_side_no_cred_is_noop(_server_env):
    env = {"GRAPE_SERVER_URL": "https://g.example.com"}  # 无 _LLM_API_KEY
    assert rt._apply_broker_token_server_side(env, "task-D", "hermes") is False


def test_server_side_server_url_fallback(monkeypatch, _server_env):
    """env 无 GRAPE_SERVER_URL 时兜底 prompt_builder 业务基址。"""
    monkeypatch.setattr(rt, "log", type("L", (), {"error": lambda *a, **k: None,
                                                  "info": lambda *a, **k: None})())
    import src.kernel.prompt_builder as pb
    monkeypatch.setattr(pb, "resolve_task_server_env",
                        lambda runtime_id=0: {"GRAPE_SERVER_URL": "https://fallback.example.com"})
    env = {"_LLM_API_KEY": "sk-REAL"}
    assert rt._apply_broker_token_server_side(env, "task-E", "hermes") is True
    assert env["_LLM_BASE_URL"].startswith("https://fallback.example.com/api/llm-proxy/t1/task-E")


def test_worker_rebases_broker_base_to_reachable_entry():
    """服务端换票只知回环 server_url → worker 必须在建箱前把中转基址重写为
    自己实测可达的入口（否则沙箱内 127.0.0.1 连不通，任务静默空转）。"""
    src = _cw_src()
    assert "rebase_broker_url" in src, "worker 侧必须重写中转基址"
    i_rebase = src.index("rebase_broker_url")
    i_prepare = src.index("sandbox_manager.prepare")
    assert i_rebase < i_prepare, "重写必须发生在建箱（配置下发）之前"


def test_worker_forwards_broker_marker_from_task_env():
    """服务端 broker 声明只走 task_env 单一通道；白名单式组 env 必须显式转发，
    否则防御层判据恒空（死代码）。"""
    src = _cw_src()
    assert 'task_env.get("GRAPE_LLM_BROKER_ENABLED")' in src, \
        "task_env 里的 broker 标记必须转发进 env"


def test_worker_rebase_predicate_on_ticket_shape_not_env_flag():
    """重写判据取实参形态（token 模块单一权威），不是可能缺失的 env 标记。"""
    src = _cw_src()
    i = src.index("rebase_broker_url")
    seg = src[max(0, i - 700):i]
    assert "is_ticket" in seg, "重写必须由票据形态触发（env 标记走 task_env 通道，可能未到）"


def test_worker_is_ticket_import_precedes_fail_closed_branch():
    """is_ticket 的导入必须在 broker fail-closed
    防御分支**之前**无条件执行——rebase 分支内的条件导入让「_LLM_BASE_URL 为空
    + flag on + raw key」路径在防御分支引用 _is_ticket 时 UnboundLocalError，
    绕过预期的 fail-closed 错误语义。"""
    src = _cw_src()
    # 无条件导入形态：4 空格缩进（函数体顶层，不在任何 if 分支内）
    assert "\n    from src.domains.runtime.agents.sandbox.token import is_ticket" in src, \
        "is_ticket 必须以函数体顶层缩进无条件导入（不在 if 分支内）"
    i_import = src.index("import is_ticket as _is_ticket")
    i_use = src.index("not _is_ticket")
    assert i_import < i_use, \
        "is_ticket 导入必须在防御分支引用点之前（空 base URL 路径不得 UnboundLocalError）"
    # 防御段内不得再有条件 import（单一导入点）
    seg = src[i_use:src.index("_main_loop = asyncio.get_running_loop()", i_use)]
    assert "import is_ticket" not in seg, "防御段内不得重复导入"


def test_llm_broker_log_url_stays_out_of_realtime_detail():
    """实时日志是前端展示面：llm_broker 行只报形态占位（url=proxy/direct），
    完整中转 URL 只进 worker 主机 journalctl（journal_detail 通道）。"""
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
    """钉面（架构守护/坏味道双轨）：
    meter 分桶投递线程化、try-acquire fast-fail、吊销按主键查、死分支清除、
    client_aborted 真实检测——源级锚，防形态回退。"""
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

    ctl_src = inspect.getsource(llm_broker_control.ctrl_resolve_token)
    assert "task_proxy_token_count" not in ctl_src, \
        "ensure_table 恒 True——名单缺表回落分支是死代码（CS1-17）"

    rev_src = inspect.getsource(rev.is_revoked)
    assert "WHERE id=?" in rev_src and "_ROW_ID" in rev_src, \
        "吊销判定必须按主键查（写键 llm-broker-revocations:<task_id>，CS4-17）"
    # B1（架构守护第 2 轮）：SQL 必须是 SQLite 方言 `?`——`%s` 在单库/SQLite
    # 拓扑下直接 near "%" 报错，embedded 全部请求 verify 即 401。
    for fn in (rev.revoke_task, rev.is_revoked, rev.clear_task):
        assert "%s" not in inspect.getsource(fn), "占位符必须是 ?（经 translate_sql 翻译）"


def test_pyroscope_dependency_declared_and_importable():
    """pyroscope-io 必须进依赖清单且可导入——
    只有接线代码、依赖不声明时，部署 venv 缺包被 WARN 吞掉，
    profile 项实际为空且不可见。"""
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
    """票据前缀判定单一权威（REQ-D14 gate）。

    token 模块改版本前缀（tkh1→tkh2）后，worker 侧判定必须自动跟随——
    字面量二次实现会把新票误判成原始 key（fail-closed 拒建箱、
    rebase_broker_url 被跳过）。"""
    from src.domains.runtime.agents.sandbox import token as token_mod

    # worker 侧不得残留字面量前缀（两处调用点都引用 is_ticket）
    src = _cw_src()
    assert '"tkh1"' not in src, "cloud_worker 不得字面量实现票据前缀判定（D14 单一权威）"

    monkeypatch.setattr(token_mod, "_TOKEN_PREFIX", "tkh2")
    assert token_mod.is_ticket("tkh2.b64.backend.123.sig"), "换版本后新票必须仍被识别"
    assert not token_mod.is_ticket("tkh1.b64.backend.123.sig"), "旧前缀不得误判为新票"
    assert not token_mod.is_ticket(""), "空值不是票据"
    assert not token_mod.is_ticket("raw-key"), "原始 key 不是票据"


def test_revocations_purge_cutoff_is_app_side_utc(monkeypatch):
    """QA 第 5/6 轮 F5/F9/B1：cutoff 在应用层按 gmtime（UTC）预计算——
    revoked_at 由 datetime('now')（UTC）写入，本地时区截断串在 CST 主机多留
    8h、负时区提前删；SQL 带修饰符的 datetime('now',?) 变体是 SQLite 私有
    方言，mysql_compat 不翻译（MySQL 1064 被巡检 except 吞掉 → 清理恒失败，
    A7 回归）。锁按批持有（整轮持锁会阻塞 is_revoked/LLM verify 路径）。
    行为级：8d 行删、6d 行留（keep_days=7）；锁 acquire 次数随批数增长。"""
    import sqlite3
    import threading
    import time as _time
    from src.domains.runtime import llm_broker_revocations as rev

    class _CountingLock:
        """锁协议包装：记录 acquire 次数（行为级锁形状证据，不看源码文本）。"""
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
    # 锁按批持有（下界断言防循环形状演进假红）：batch=1 一行至少 2 次 acquire
    # （删除批 + 收尾空批）；整轮持锁只有 1 次——正是要防的形态
    assert lock.acquires >= 2, f"锁必须按批持有（F5）：batch=1 一行应至少 acquire 2 次，实际 {lock.acquires}"
    assert rev.purge_old_rows(keep_days=7) == 0, "幂等：无超期行时零删除"

    # B1（第 6 轮）：purge 判定的 SQL 翻译后不得残留 SQLite 私有 datetime 变体
    from src.kernel.mysql_compat import translate_sql
    translated = translate_sql(
        f"SELECT id FROM {rev.TABLE} WHERE revoked_at != '' AND revoked_at < ? "
        f"ORDER BY revoked_at, id LIMIT ?")
    assert "datetime(" not in translated, \
        "purge 判定走 `?` 参数，翻译后不得含 SQLite 私有 datetime 变体（B1）"

def test_revocations_write_side_is_app_utc():
    """钉面：revoke 写入侧 revoked_at 显式传应用层 UTC 值——DDL DEFAULT
    datetime('now') 在 MySQL 侧翻译为服务器本地 NOW()，非 UTC 主机写入与
    purge cutoff（gmtime UTC）各偏一个时区；写入侧改为显式 `?` 参数后，
    写/清两侧同口径，保留窗口与部署时区解耦。"""
    import sqlite3
    import time as _time
    from src.domains.runtime import llm_broker_revocations as rev

    # 源码级：插入语句不得依赖 DB 侧时间函数（与 B1 同款防回归形态）。
    # 只查 docstring 之后的可执行段——docstring 允许解释「为什么不用」。
    import inspect
    src_text = inspect.getsource(rev.revoke_task)
    body = src_text.split('"""', 2)[2] if src_text.count('"""') >= 2 else src_text
    assert "datetime(" not in body, \
        "revoke 写入不得用 DB 侧时间函数（MySQL 翻译为本地 NOW()，时区口径分裂）"
    assert "VALUES (?, ?, ?)" in body, "revoked_at 必须显式 `?` 参数传入"

    # 行为级：写入的 revoked_at 与 UTC now 同口径（±2min 容差，任何主机时区都过）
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
    # calendar.timegm 直接按 UTC 解析串，不做本地时区/DST 换算——任何部署
    # 时区（含启用夏令时的时区）下，写入串与断言时钟都只差执行耗时。
    import calendar as _calendar
    written = _calendar.timegm(_time.strptime(ts, "%Y-%m-%d %H:%M:%S"))
    assert abs(written - _time.time()) <= 120, \
        f"revoked_at 必须与应用层 gmtime UTC 同口径（±120s 容差）：{ts}"
    sql_lines = [l for l in inspect.getsource(rev.purge_old_rows).splitlines()
                 if "revoked_at <" in l]
    assert sql_lines and all("datetime(" not in l for l in sql_lines), \
        "purge 判定 SQL 不得含 SQLite 私有 datetime 变体（B1）"


def test_ctrl_audit_purge_lock_is_per_batch():
    """行为级：审计清理（broker_ctrl_audit.purge_old_rows）锁必须按批持有——
    整轮持锁会在积压库首次清理期间长持 insight 域锁，meter/控制面审计写入
    全部排队（与 revocations.purge_old_rows 的按批口径一致）。"""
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
    # 按批持有：断言批数下界而非精确次数（循环形状演进——如尾批合并——
    # 不应让本用例假红）；整轮持锁只有 1 次，正是要防的形态
    assert lock.acquires >= 3, \
        f"锁必须按批持有：batch=1 两行至少 acquire 3 次（2 删除批+收尾批），实际 {lock.acquires}"
