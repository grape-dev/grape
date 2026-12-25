"""Issue #5271：分库（三库）拓扑下 latest_task_messages 读侧必须命中 runtime 库。

背景（生产实测）：`latest_task_messages()` 读侧直连进程主库（mgmt）查 runtime 域
`task_messages` → 三库拓扑下 `Table 'grape_prod_mgmt.task_messages' doesn't exist`
（1146），被 except 吞成 WARNING 后返回 `[]`，1 小时约 3.5k 条（占本仓告警 99.9%）；
pipeline_status（最新消息/阻塞原因）与 stall_observe（静默观测）长期拿不到真实数据。

根因与 Issue #4375 同形：读侧绕过 `_any_cursor()`（内核 `route_of` 唯一判定），自己
拿 `session_manager.db` + `db_lock` 直查。修法：复用 `_any_cursor()`，try/except 覆盖
取游标阶段（`DomainUnavailable` 在 with 入口抛），失败留痕按 task_id 时间窗限频。

本用例锁五件事：
1. 三库拓扑（进程库 = mgmt 哨兵）下读走 runtime 域游标，返回 seq 升序真实消息；
2. 全程不触达进程主库（mgmt），且无 `query failed` WARNING；
3. 三库缺 `GRAPE_DSN_RUNTIME` 时显式 DomainUnavailable → 降级 `[]` + 留痕，绝不回落 mgmt；
4. 失败留痕按 task_id 限频：同 task 窗口内只一条，不同 task 各自留痕；
5. 单库/sqlite 拓扑不回归（`local` 路由照常读到真实行）；
6. 源码棘轮：该函数不得再出现进程主库直连（`session_manager` / `db_lock`）。
"""
import inspect

import pytest

from src.domains.runtime import public as rt
from src.kernel import db_registry
from src.kernel.session_manager import db, db_lock

_TASK = "t_5271_routing"
_RUNTIME_DSN = "mysql://runtime_user:***@127.0.0.1:3306/grape_prod_runtime"  # secrets-check: allow (test fixture, placeholder credentials)
_PROCESS_DB = "grape_prod_mgmt"


class _BombMain:
    """进程主库哨兵：读侧任何触达即证明「读落到了 mgmt 库」（本 Issue 根因）。"""

    def cursor(self, *a, **kw):  # pragma: no cover - 触达即失败
        raise AssertionError("latest_task_messages 触达进程主库（mgmt）—— Issue #5271 回归")

    def commit(self, *a, **kw):  # pragma: no cover
        raise AssertionError("latest_task_messages 触达进程主库（mgmt）—— Issue #5271 回归")


class _MsgCursor:
    """runtime 域游标桩：按 SQL 子串回答 task_messages 行，记录执行过的语句。"""

    def __init__(self, rows=None, exc=None):
        self.rows = list(rows or [])
        self.exc = exc
        self.executed = []
        self.closed = False

    def execute(self, sql, params=None):
        self.executed.append((" ".join(sql.split()), params))
        if self.exc is not None:
            raise self.exc
        return self

    def fetchall(self):
        return list(self.rows)

    def close(self):
        self.closed = True


class _FakeConn:
    def __init__(self, cur):
        self._cur = cur

    def cursor(self, *a, **kw):
        return self._cur

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


@pytest.fixture(autouse=True)
def _reset_warn_throttle():
    """告警节流表是进程级状态：逐用例重置，避免跨用例互相吞日志。"""
    _reset_warn_state()
    yield
    _reset_warn_state()


def _reset_warn_state():
    if rt._latest_msg_warn_deduper is not None:
        rt._latest_msg_warn_deduper.reset()


@pytest.fixture
def three_db(monkeypatch):
    """真实三库拓扑：进程域 = mgmt（主库哨兵），runtime 域 DSN 可配/可不配。"""
    monkeypatch.setenv("GRAPE_DOMAIN_LIB", "1")
    monkeypatch.setenv("DEVOPS_DB_NAME", _PROCESS_DB)
    monkeypatch.delenv("GRAPE_PROCESS_ROLE", raising=False)
    monkeypatch.delenv("GRAPE_DSN_MGMT", raising=False)
    monkeypatch.delenv("GRAPE_DSN_INSIGHT", raising=False)
    monkeypatch.setattr(db_registry, "_forbidden", set(), raising=False)
    monkeypatch.setattr(db_registry, "_retry_after", {}, raising=False)
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", _BombMain(), raising=False)
    return monkeypatch


def _install_runtime_domain(monkeypatch, cur):
    """三库拓扑：runtime 域有自有 DSN，域连接拿到注入的假游标。"""
    monkeypatch.setenv("GRAPE_DSN_RUNTIME", _RUNTIME_DSN)
    monkeypatch.setattr(db_registry, "domain_db",
                        lambda d: _FakeConn(cur) if d == "runtime" else None)
    return cur


# ── ① 三库拓扑：读走 runtime 域，seq 升序，不碰 mgmt ────────────────────────
def test_three_db_reads_runtime_domain(three_db):
    # runtime 库里的行（SQL 按 seq DESC 取，函数内部 reverse 成升序）
    cur = _install_runtime_domain(three_db, _MsgCursor(rows=[
        (2, "bash", '{"cmd":"ls"}', "second", "2026-12-01T10:00:02", 2),
        (1, "bash", '{"cmd":"pwd"}', "first", "2026-12-01T10:00:01", 1),
    ]))

    out = rt.latest_task_messages(_TASK, limit=50)

    assert [m["seq"] for m in out] == [1, 2], "返回必须按 seq 升序"
    assert out[0]["content"] == "first" and out[1]["content"] == "second"
    assert set(out[0]) == {"type", "tool", "input_json", "content", "created_at", "seq"}

    assert cur.executed, "读没有走 runtime 域游标（疑似直连进程主库）"
    sql, args = cur.executed[0]
    assert sql == ("SELECT type, tool, input_json, content, created_at, seq "
                   "FROM task_messages WHERE task_id=? ORDER BY seq DESC LIMIT ?")
    assert args == (_TASK, 50)


def test_three_db_read_does_not_touch_process_db(three_db, caplog):
    _install_runtime_domain(three_db, _MsgCursor(rows=[
        (1, "message", "", "hello", "2026-12-01T10:00:01", 1)]))

    with caplog.at_level("WARNING"):
        out = rt.latest_task_messages(_TASK)

    assert out and out[0]["content"] == "hello"
    assert "latest_task_messages: query failed" not in caplog.text, (
        "读取发生了降级（疑似回落到 mgmt → 1146）")


def test_empty_task_id_short_circuits(three_db):
    cur = _install_runtime_domain(three_db, _MsgCursor(rows=[]))
    assert rt.latest_task_messages("") == []
    assert rt.latest_task_messages(None) == []
    assert cur.executed == [], "空 task_id 不应发起查询"


# ── ② 缺 GRAPE_DSN_RUNTIME：显式 DomainUnavailable → [] + 留痕，不回落 mgmt ──
def test_missing_runtime_dsn_degrades_without_falling_back(three_db, caplog):
    three_db.delenv("GRAPE_DSN_RUNTIME", raising=False)

    with caplog.at_level("WARNING"):
        out = rt.latest_task_messages(_TASK)

    assert out == [], "缺 DSN 应显式降级为 []"
    text = caplog.text
    assert f"latest_task_messages: query failed task={_TASK}" in text
    assert "GRAPE_DSN_RUNTIME" in text, "留痕须带 DomainUnavailable 原因（缺哪个 DSN）"
    assert "route=unavailable" in text, f"留痕须带路由事实串（与「旧进程未重启」分流）: {text}"
    # 脱敏硬约束：日志会被集中采集，不得出现账号或完整 DSN
    assert "runtime_user" not in text and "mysql://" not in text


# ── ③ 失败留痕按 task_id 限频（3.5k 条/小时 → 窗口内每 task 一条）──────────────
def test_failure_warning_is_throttled_per_task(three_db, caplog):
    three_db.delenv("GRAPE_DSN_RUNTIME", raising=False)

    with caplog.at_level("WARNING"):
        for _ in range(5):
            assert rt.latest_task_messages("t_5271_a") == []
        rt.latest_task_messages("t_5271_b")  # 不同 task 不受另一 task 的节流影响

    hits = [r for r in caplog.records
            if "latest_task_messages: query failed" in r.getMessage()]
    tasks = [r.getMessage() for r in hits]
    assert len(hits) == 2, f"同 task 应只留一条、不同 task 各一条，实际 {len(hits)}"
    assert sum("task=t_5271_a" in m for m in tasks) == 1
    assert sum("task=t_5271_b" in m for m in tasks) == 1


def test_second_warning_after_window(three_db, caplog, monkeypatch):
    """时间窗过了之后同一 task 再次失败必须继续留痕（不能变成永久静默）。"""
    three_db.delenv("GRAPE_DSN_RUNTIME", raising=False)
    clock = {"now": 1_000.0}
    monkeypatch.setattr(rt, "_now", lambda: clock["now"])

    with caplog.at_level("WARNING"):
        rt.latest_task_messages(_TASK)
        clock["now"] += rt._LATEST_MSG_WARN_WINDOW_DEFAULT + 1
        rt.latest_task_messages(_TASK)

    hits = [r for r in caplog.records
            if "latest_task_messages: query failed" in r.getMessage()]
    assert len(hits) == 2, "跨时间窗后的再次失败必须留痕"


def test_success_clears_throttle(three_db, caplog):
    """恢复后再次故障不能被旧的节流项吞掉：成功读取会清空该 task 的节流项。"""
    cur = _install_runtime_domain(three_db, _MsgCursor(rows=[], exc=RuntimeError("boom")))
    with caplog.at_level("WARNING"):
        assert rt.latest_task_messages(_TASK) == []
        cur.exc = None                       # 故障恢复：成功一次
        assert rt.latest_task_messages(_TASK) == []
        cur.exc = RuntimeError("boom again")  # 再次故障
        assert rt.latest_task_messages(_TASK) == []

    hits = [r for r in caplog.records
            if "latest_task_messages: query failed" in r.getMessage()]
    assert len(hits) == 2, f"成功一次后的再次故障必须留痕，实际 {len(hits)}"


# ── ④ 单库/sqlite 拓扑不回归（route=local → 进程主库）────────────────────────
def test_single_db_sqlite_reads_messages():
    task_id = "t_5271_sqlite"
    rows = [(1, "message", "", "单库第一条", "2026-12-01T10:00:01"),
            (2, "message", "", "单库第二条", "2026-12-01T10:00:02")]
    try:
        with db_lock:
            c = db.cursor()
            for seq, mtype, _tool, content, created in rows:
                c.execute(
                    "INSERT INTO task_messages (task_id, seq, type, content, created_at) "
                    "VALUES (?,?,?,?,?)", (task_id, seq, mtype, content, created))
            db.commit()

        out = rt.latest_task_messages(task_id)

        assert [m["seq"] for m in out] == [1, 2]
        assert [m["content"] for m in out] == ["单库第一条", "单库第二条"]
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM task_messages WHERE task_id=?", (task_id,))
            db.commit()


# ── ⑤ 源码棘轮：不得再出现进程主库直连 ──────────────────────────────────────
def _code_only(fn) -> str:
    """只取函数**代码**（剥掉 docstring），避免「注释写了根因就红」。"""
    import ast
    import textwrap

    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    node = tree.body[0]
    body = getattr(node, "body", [])
    if (body and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)):
        node.body = body[1:]
    return ast.unparse(tree)


def test_latest_task_messages_uses_any_cursor_only():
    src = _code_only(rt.latest_task_messages)
    assert "_any_cursor" in src
    assert "session_manager" not in src, (
        "读侧仍在用进程主库直连（Issue #5271 根因）")
    assert "db_lock" not in src and "db.cursor" not in src


def test_latest_task_messages_does_not_reimplement_routing():
    """棘轮：不得自带 `uses_own_dsn` 二选一（Issue #4375 静默回落口子）。"""
    src = _code_only(rt.latest_task_messages)
    assert "uses_own_dsn" not in src
    assert "read_cursor_for" not in src and "cursor_for" not in src, (
        "路由判定只应留在 _any_cursor 一处")


def test_warn_throttle_table_is_bounded(monkeypatch):
    """节流表有上限（task 无限增长时淘汰最早项），不得成为内存泄漏源。"""
    monkeypatch.setenv("GRAPE_LATEST_MSG_WARN_MAX_KEYS", "8")
    _reset_warn_state()
    for i in range(13):
        rt._warn_latest_task_messages(f"t_{i}", RuntimeError("x"))
    keys = rt._latest_msg_warn_deduper.active_keys()
    assert len(keys) <= 8
    assert "t_12" in keys


def test_warn_window_default_and_env_override(monkeypatch):
    assert rt._LATEST_MSG_WARN_WINDOW_DEFAULT > 0
    assert isinstance(rt._LATEST_MSG_WARN_WINDOW_DEFAULT, float)
    # 防回退到 1s 级别的「等于没限频」
    assert rt._LATEST_MSG_WARN_WINDOW_DEFAULT >= 60
    monkeypatch.setenv("GRAPE_LATEST_MSG_WARN_WINDOW", "120")
    assert rt._latest_msg_warn_window_s() == 120.0
    monkeypatch.setenv("GRAPE_LATEST_MSG_WARN_MAX_KEYS", "8")
    assert rt._latest_msg_warn_max_keys() == 8
    # 非法值回退默认，避免运维误配把限频关掉
    monkeypatch.setenv("GRAPE_LATEST_MSG_WARN_WINDOW", "0")
    assert rt._latest_msg_warn_window_s() == rt._LATEST_MSG_WARN_WINDOW_DEFAULT


@pytest.mark.parametrize("raw", ["inf", "-inf", "1e999", "nan"])
def test_warn_limits_fallback_on_non_finite_and_overflow(monkeypatch, raw):
    """非有限值/溢出必须回退默认，不得把 ValueError/OverflowError 冒出降级块。"""
    monkeypatch.setenv("GRAPE_LATEST_MSG_WARN_WINDOW", raw)
    assert rt._latest_msg_warn_window_s() == rt._LATEST_MSG_WARN_WINDOW_DEFAULT
    monkeypatch.setenv("GRAPE_LATEST_MSG_WARN_MAX_KEYS", raw)
    assert rt._latest_msg_warn_max_keys() == rt._LATEST_MSG_WARN_MAX_KEYS_DEFAULT


def test_warn_max_keys_clamped_to_ceiling(monkeypatch):
    """有限但巨大的 env 值必须收敛到硬顶，否则节流表退化为近乎无界。"""
    monkeypatch.setenv("GRAPE_LATEST_MSG_WARN_MAX_KEYS", "1e308")
    assert rt._latest_msg_warn_max_keys() == rt._LATEST_MSG_WARN_MAX_KEYS_CEILING
