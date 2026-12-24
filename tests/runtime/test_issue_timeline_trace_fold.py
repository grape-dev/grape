"""系统留痕事件（runtime_retry/stalled/blocked）时间线口径。

留痕行由 record_observability_timeline 写入：source=system、actor=grape-runtime，
payload 指向原事件。它们没有任务、没有引擎、没有执行日志，因此：

1. 不能作为节点「最新事件」参与任何状态聚合（会把原节点真实状态覆盖成完成/失败）；
2. 流水线/详情接口要回填 origin_event_seq，并把留痕标记与次数挂到原事件行，
   供前端折叠展示；回填只写展示字段，绝不改写 payload 投影。
"""
import os

os.environ.setdefault(
    "DEVOPS_DB_PATH",
    os.path.join(os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"),
)

import contextlib

from src.domains.runtime.pipeline_status import STATUS_COMPLETED, compute_node_statuses


class _FakeCursor:
    def __init__(self, rows_by_sql=(), default_rows=()):
        self._rows_by_sql = list(rows_by_sql)
        self._default_rows = list(default_rows)
        self._rows = []
        self.queries = []

    def execute(self, sql, params=None):
        self.queries.append((sql, params))
        for needle, rows in self._rows_by_sql:
            if needle in sql:
                self._rows = list(rows)
                return self
        self._rows = list(self._default_rows)
        return self

    def fetchall(self):
        return self._rows

    def close(self):
        return None


class _FakeDb:
    def __init__(self, cursor):
        self._cur = cursor

    def cursor(self, *args, **kwargs):
        return self._cur


class _CountingLock:
    def __init__(self):
        self.uses = 0

    def __enter__(self):
        self.uses += 1

    def __exit__(self, *a):
        return False


def test_trace_event_types_are_the_system_records():
    from src.domains.runtime.pipeline_status import SYSTEM_TRACE_EVENT_TYPES

    assert SYSTEM_TRACE_EVENT_TYPES == (
        "runtime_retry",
        "runtime_stalled",
        "runtime_blocked",
        "runtime_disposal",
    )


def test_is_system_trace_event_truth_table():
    from src.domains.runtime.pipeline_status import SYSTEM_TRACE_EVENT_TYPES, is_system_trace_event

    for t in SYSTEM_TRACE_EVENT_TYPES:
        assert is_system_trace_event({"event_type": t, "actor": "grape-runtime"})
        assert is_system_trace_event({"event_type": t, "source": "system"})
        # 同名但非系统写入的（人工/外部平台）不算留痕
        assert not is_system_trace_event({"event_type": t, "actor": "gitcode"})
    assert not is_system_trace_event({"event_type": "issue_opened", "source": "system"})
    assert not is_system_trace_event(None)


def test_node_status_ignores_trace_event_when_real_event_exists():
    nodes = [{"id": "qa", "tag": "qa"}]
    events = [
        {"seq": 10, "agent_type": "qa", "event_type": "pull_request_updated",
         "status": "failed"},
        # 重派留痕：状态跟着任务终态走（completed），但不能顶替 qa 的真实失败
        {"seq": 11, "agent_type": "qa", "event_type": "runtime_retry",
         "actor": "grape-runtime", "source": "system", "status": "completed"},
    ]
    got, _statuses = compute_node_statuses(nodes, events, "qa")
    assert got[0]["latest_event"]["seq"] == 10
    assert got[0]["node_status"] != STATUS_COMPLETED


def test_trace_origins_and_retry_count_are_backfilled():
    """生产形态：详情页 events 不带宽 payload，留痕行靠 origin_loader 补查；
    原事件不在窗口内只补 origin、不建行。"""
    events = [
        {"seq": 100, "event_type": "pull_request_updated", "actor": "gitcode"},
        {"seq": 101, "event_type": "runtime_retry", "actor": "grape-runtime"},
        {"seq": 102, "event_type": "runtime_stalled", "actor": "grape-runtime"},
        {"seq": 103, "event_type": "runtime_blocked", "source": "system"},
    ]
    from src.domains.runtime.pipeline_status import attach_trace_origins

    seen = {}

    def load(seqs):
        seen["seqs"] = sorted(seqs)
        return {101: 100, 102: 99}

    attach_trace_origins(events, origin_loader=load)
    by_seq = {e["seq"]: e for e in events}
    assert seen["seqs"] == [101, 102, 103]
    assert by_seq[101]["origin_event_seq"] == 100
    assert by_seq[102]["origin_event_seq"] == 99
    assert "origin_event_seq" not in by_seq[103]
    assert by_seq[100]["retry_count"] == 1
    assert 99 not in by_seq  # 原事件不在列表里，不凭空建行
    assert all("retry_count" not in e for e in events if e["seq"] != 100)


def test_pipeline_route_uses_the_shared_resolver():
    """仓库流水线页与详情页共用同一 resolver，不得各写一套。"""
    from src.domains.runtime.routes.pipeline import _attach_trace_origins

    cur = _FakeCursor([("FROM events", [(201, '{"event_seq": 200}')])])
    events = [{"seq": 201, "event_type": "runtime_retry", "actor": "grape-runtime"}]
    _attach_trace_origins(_FakeDb(cur), contextlib.nullcontext(), events)
    assert events[0]["origin_event_seq"] == 200
    assert events[0]["is_trace"] is True and events[0]["trace_kind"] == "retry"


def test_trace_origins_loader_failure_is_silent():
    from src.domains.runtime.pipeline_status import attach_trace_origins

    events = [{"seq": 301, "event_type": "runtime_retry", "actor": "grape-runtime"}]

    def boom(seqs):
        raise RuntimeError("db down")

    attach_trace_origins(events, origin_loader=boom)
    assert "origin_event_seq" not in events[0]


def test_trace_origins_inline_payload_zero_query():
    """payload 已在行内时不应该再触发补查。"""
    from src.domains.runtime.pipeline_status import attach_trace_origins

    events = [
        {"seq": 10, "event_type": "agent_execution", "agent_type": "coding",
         "actor": "grape-bot", "payload": "{}"},
        {"seq": 11, "event_type": "runtime_retry", "agent_type": "coding",
         "actor": "grape-runtime", "payload": '{"event_seq": 10, "task_id": "t2"}'},
        {"seq": 12, "event_type": "runtime_retry", "agent_type": "coding",
         "actor": "grape-runtime", "payload": {"event_seq": 10, "task_id": "t3"}},
    ]
    called = []

    def load(seqs):
        called.append(seqs)
        return {}

    attach_trace_origins(events, origin_loader=load)
    assert called == []
    assert events[1]["origin_event_seq"] == 10
    assert events[2]["origin_event_seq"] == 10
    assert events[0]["retry_count"] == 2
    assert "origin_event_seq" not in events[0]


def test_issue_detail_route_wires_trace_origins():
    """详情页路由必须真的调用 attach_trace_origins——不改这一行，前端折叠永远拿不到字段。"""
    src_path = os.path.join(os.path.dirname(__file__), "..", "..",
                            "src", "domains", "runtime", "routes", "issues.py")
    with open(src_path, encoding="utf-8") as f:
        src = f.read()
    body_start = src.index("def get_issue_pipeline_by_id(")
    body_end = src.index("\ndef ", body_start + 10)  # 顶层下一个函数（嵌套 def 有缩进）
    body = src[body_start:body_end]
    assert "attach_trace_origins_for(" in body


def test_agent_events_route_wires_trace_origins():
    """Agent 事件列表把 recent_events 交给共享装配，且装配在 db_lock 之外调用。

    A11 整改后 mgmt 不再自取 runtime 句柄：装配统一走 runtime/public 入口
    `_rt_agents.attach_event_trace_origins`（域内自持读通道与锁）。
    """
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    tree = ast.parse(
        (root / "src/domains/mgmt/routes/agents.py").read_text(encoding="utf-8"))

    class _Finder(ast.NodeVisitor):
        def __init__(self):
            self.hits = []
            self._withs = []

        def visit_With(self, node):
            self._withs.append(ast.unparse(node.items[0].context_expr))
            self.generic_visit(node)
            self._withs.pop()

        def visit_Call(self, node):
            fn = node.func
            name = getattr(fn, "id", None) or getattr(fn, "attr", None)
            if name == "attach_event_trace_origins":
                self.hits.append(
                    ([ast.unparse(a) for a in node.args], list(self._withs)))
            self.generic_visit(node)

    finder = _Finder()
    finder.visit(tree)
    assert len(finder.hits) == 1, "Agent 事件列表应只有一处留痕装配调用"
    args, withs = finder.hits[0]
    assert "recent_events" in args, "留痕装配必须接收 recent_events"
    assert not any("db_lock" in w for w in withs), "留痕装配不得在 db_lock 内调用"

    # 跨域红线：路由不得再直连 runtime 域库（db_pair 调用）或旧模块路径（CS3-01）。
    tree_calls = {
        getattr(n.func, "id", None) or getattr(n.func, "attr", None)
        for n in ast.walk(tree) if isinstance(n, ast.Call)}
    assert "db_pair" not in tree_calls, "A11：mgmt 路由不得自取 runtime 域句柄直查 events 表"
    assert "src.api.pipeline_status" not in ast.unparse(tree), \
        "CS3-01：旧模块路径须清零"


def test_trace_origins_noop_on_empty_input():
    from src.domains.runtime.routes.pipeline import _attach_trace_origins

    events = []
    _attach_trace_origins(_FakeDb(_FakeCursor()), contextlib.nullcontext(), events)
    assert events == []


def test_trace_kind_is_emitted_for_every_trace_row():
    """口径单一来源：后端给每一行留痕下发 is_trace / trace_kind。"""
    from src.domains.runtime.pipeline_status import attach_trace_origins

    events = [
        {"seq": 1, "event_type": "runtime_retry", "actor": "grape-runtime",
         "payload": {"event_seq": 1}},
        {"seq": 2, "event_type": "runtime_stalled", "actor": "grape-runtime",
         "payload": {"event_seq": 1}},
        {"seq": 3, "event_type": "runtime_blocked", "source": "system",
         "payload": {"event_seq": 1}},
        {"seq": 4, "event_type": "issue_opened", "actor": "gitcode"},
    ]
    attach_trace_origins(events)
    assert events[0]["is_trace"] is True and events[0]["trace_kind"] == "retry"
    assert events[1]["is_trace"] is True and events[1]["trace_kind"] == "stalled"
    assert events[2]["is_trace"] is True and events[2]["trace_kind"] == "blocked"
    assert "is_trace" not in events[3]
    assert events[0]["trace_marks"] == {"retry": 1, "stalled": 1, "blocked": 1}
    assert events[0]["retry_count"] == 1


def test_resolver_links_stalled_blocked_through_agent_tasks():
    """stalled/blocked 的 payload 只有 task_id，必须能在同一把锁里反查 event_seq。"""
    from src.domains.runtime.pipeline_status import trace_origin_resolver

    cur = _FakeCursor([
        ("FROM events", [
            (501, '{"task_id": "t_stall"}'),
            (502, '{"task_id": "t_block"}'),
            (503, '{"task_id": "t_missing"}'),
            (504, '{"event_seq": 500}'),
        ]),
        ("FROM agent_tasks", [("t_stall", 500), ("t_block", 500)]),
    ])
    lock = _CountingLock()
    got = trace_origin_resolver(_FakeDb(cur), lock)([501, 502, 503, 504])
    assert got[501]["origin"] == 500 and got[502]["origin"] == 500
    assert got[504]["origin"] == 500
    assert 503 not in got or not got[503]["origin"], "无法反查时不得臆造 origin"
    assert lock.uses == 1, "两次补查必须在同一把锁内完成（CS7-02）"
    assert len([q for q, _ in cur.queries if "FROM agent_tasks" in q]) == 1, \
        "task_id 反查应合并成一次查询"


def test_resolver_skips_task_query_when_payload_has_event_seq():
    from src.domains.runtime.pipeline_status import trace_origin_resolver

    cur = _FakeCursor([("FROM events", [(601, '{"event_seq": 600}')])])
    got = trace_origin_resolver(_FakeDb(cur), contextlib.nullcontext())([601])
    assert got[601]["origin"] == 600
    assert not [q for q, _ in cur.queries if "FROM agent_tasks" in q]


def test_resolver_resolves_receipt_origin_and_kind_from_failed_event_seq():
    """失败/挂起回执用 failed_event_seq 指向原执行，receipt_kind 供前端区分结论。"""
    from src.domains.runtime.pipeline_status import trace_origin_resolver

    cur = _FakeCursor([("FROM events", [
        (701, '{"receipt_kind": "failed", "failed_event_seq": 690}'),
        (702, '{"receipt_kind": "unconsumed_hold", "failed_event_seq": 0}'),
    ])])
    got = trace_origin_resolver(_FakeDb(cur), contextlib.nullcontext())([701, 702])
    assert got[701] == {"origin": 690, "receipt_kind": "failed"}
    assert got[702] == {"origin": 0, "receipt_kind": "unconsumed_hold"}
    assert not [q for q, _ in cur.queries if "FROM agent_tasks" in q]


def test_resolver_keeps_disposal_out_of_receipt_origins():
    """处置留痕也带 failed_event_seq，但它不是回执：不得并入失败行而消失在时间线。"""
    from src.domains.runtime.pipeline_status import trace_origin_resolver

    cur = _FakeCursor([("FROM events", [
        (902, '{"event_seq": null, "failed_event_seq": 880, "task_id": ""}'),
    ])])
    got = trace_origin_resolver(_FakeDb(cur), contextlib.nullcontext())([902])
    assert got[902] == {"origin": 0, "receipt_kind": ""}
    assert not [q for q, _ in cur.queries if "FROM agent_tasks" in q]


def test_receipt_rows_project_kind_and_origin_without_payload():
    """看板行 payload 为空：投影仍保留 receipt_kind，并把 failed_event_seq 解成 origin。"""
    from src.domains.runtime.pipeline_status import attach_trace_origins

    events = [
        {"seq": 690, "event_type": "agent_execution", "actor": "grape-bot", "status": "failed"},
        {"seq": 701, "event_type": "runtime_blocked", "actor": "grape-runtime",
         "status": "completed", "payload": ""},
    ]

    def load(seqs):
        assert seqs == [701]
        return {701: {"origin": 690, "receipt_kind": "failed"}}

    attach_trace_origins(events, origin_loader=load)
    row = events[1]
    assert row["is_trace"] is True and row["trace_kind"] == "blocked"
    assert row["receipt_kind"] == "failed"
    assert row["origin_event_seq"] == 690
    # 回执不是重派/停滞留痕，不并入原事件行的 trace_marks 徽标
    assert "trace_marks" not in events[0]


def test_receipt_without_payload_is_still_marked_even_when_origin_unknown():
    """挂起回执 failed_event_seq=0：仍要下发 receipt_kind，否则看板回落成「执行阻塞」。"""
    from src.domains.runtime.pipeline_status import attach_trace_origins

    events = [{"seq": 801, "event_type": "runtime_blocked", "source": "system",
               "status": "completed", "payload": ""}]
    attach_trace_origins(
        events, origin_loader=lambda seqs: {801: {"origin": 0, "receipt_kind": "unconsumed_hold"}})
    assert events[0]["receipt_kind"] == "unconsumed_hold"
    assert "origin_event_seq" not in events[0]


def test_payload_projection_is_never_overwritten():
    """对外投影不变（F-1）：解析结果只用于回填展示字段，绝不动 events[].payload。"""
    from src.domains.runtime.pipeline_status import attach_trace_origins

    events = [
        {"seq": 700, "event_type": "agent_execution", "actor": "grape-bot",
         "payload": {"files": ["a.py"]}},
        {"seq": 701, "event_type": "runtime_retry", "actor": "grape-runtime",
         "payload": {"files": []}},
    ]

    attach_trace_origins(events, origin_loader=lambda seqs: {701: 700})
    assert events[1]["payload"] == {"files": []}, "留痕行 payload 被原始列文本覆盖"
    assert all(isinstance(e.get("payload"), dict) for e in events), "响应内 payload 类型不一致"
    assert "task_id" not in events[1]["payload"], "原始 payload 字段泄漏到投影"
    assert events[1]["origin_event_seq"] == 700
    assert events[1]["is_trace"] is True and events[1]["trace_kind"] == "retry"
    assert events[0]["retry_count"] == 1


def test_both_routes_share_the_same_resolver():
    """补查闭包只应有一份：两条路由都注入 pipeline_status 的解析器工厂。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    pipe = (root / "src/domains/runtime/routes/pipeline.py").read_text(encoding="utf-8")
    issues = (root / "src/domains/runtime/routes/issues.py").read_text(encoding="utf-8")
    body = issues[issues.index("def get_issue_pipeline_by_id("):]
    body = body[:body.index("\ndef ", 10)]
    for src in (pipe, body):
        assert "attach_trace_origins_for(" in src
        assert "SELECT seq, payload FROM events" not in src, "路由里仍有重复的补查 SQL"


def test_latest_event_consumers_also_exclude_trace_rows():
    """F-2：末节点全绿检测与 A2A 最新事件判定也按 MAX(seq) 取最新事件，
    必须同口径排除留痕，否则留痕行会顶替原节点真实终态。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    center = (root / "src/domains/runtime/issues_center.py").read_text(encoding="utf-8")
    pub = (root / "src/domains/runtime/public/__init__.py").read_text(encoding="utf-8")

    body = center[center.index("def _issue_latest_event_status_by_agent("):]
    body = body[:body.index("\ndef ", 10)]
    assert "SYSTEM_TRACE_EVENT_TYPES" in body, "末节点全绿检测未排除留痕"
    assert body.count("_event_scope_sql(_num_s, \"e") == 2, "内外层只排除了一个"
    scope = center[center.index("def _event_scope_sql("):]
    scope = scope[:scope.index("\ndef ", 10)]
    assert "SYSTEM_TRACE_EVENT_TYPES" in scope and "event_type NOT IN" in scope

    brief = pub[pub.index("def latest_event_brief("):]
    brief = brief[:brief.index("\ndef ", 10)]
    assert "SYSTEM_TRACE_EVENT_TYPES" in brief, "A2A 最新事件判定未排除留痕"
    assert "event_type NOT IN ({_trace_ph})" in brief


def test_trace_constants_are_named_not_literal():
    """CS2-01：判定用的 actor/source 用具名常量，别处复用不靠裸字符串。"""
    from pathlib import Path

    from src.domains.runtime import pipeline_status as ps

    assert ps.TRACE_ACTOR == "grape-runtime"
    assert ps.TRACE_SOURCE == "system"
    src = Path(__file__).resolve().parents[2].joinpath(
        "src/kernel/system_trace_events.py").read_text(encoding="utf-8")
    body = src[src.index("def is_system_trace_event("):]
    assert "TRACE_ACTOR" in body and "TRACE_SOURCE" in body
    assert '"grape-runtime"' not in body, "判定仍在用裸字符串"
    # 业务层只从 kernel 引用，不再自己声明一份
    api = Path(__file__).resolve().parents[2].joinpath(
        "src/domains/runtime/pipeline_status.py").read_text(encoding="utf-8")
    assert "from src.kernel.system_trace_events import" in api
    assert "def is_system_trace_event(" not in api


def test_degraded_lookup_is_logged():
    """CS3-02：loader 失败要留可观测信号，不能静默吞掉。"""
    from pathlib import Path

    from src.domains.runtime import pipeline_status as ps

    events = [{"seq": 801, "event_type": "runtime_retry", "actor": "grape-runtime"}]

    def boom(seqs):
        raise RuntimeError("db down")

    ps.attach_trace_origins(events, origin_loader=boom)
    assert "origin_event_seq" not in events[0]
    src = Path(__file__).resolve().parents[2].joinpath(
        "src/domains/runtime/pipeline_status.py").read_text(encoding="utf-8")
    assert "trace origins: lookup failed" in src, "降级无日志"


def test_trace_type_list_has_a_single_python_source():
    """F-5：留痕类型清单只允许一份 Python 声明（kernel），其余引用它。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    decl = '("runtime_retry", "runtime_stalled", "runtime_blocked", "runtime_disposal")'
    hits = []
    for path in (root / "src").rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="ignore")
        if decl in text:
            hits.append(str(path.relative_to(root)))
    assert hits == ["src/kernel/system_trace_events.py"], f"清单存在多份声明: {hits}"

    cleanup = (root / "src/domains/runtime/engine/cleanup.py").read_text(encoding="utf-8")
    assert "_TIMELINE_EVENT_TYPES = SYSTEM_TRACE_EVENT_TYPES" in cleanup
    ddl = (root / "src/domains/runtime/migrations_ddl.py").read_text(encoding="utf-8")
    assert "src/kernel/system_trace_events.py" in ddl, "SQL 字面量处缺口径指针注释"


def test_event_detail_route_attaches_trace_fields():
    """F-1：/api/events/detail/{seq} 必须下发 is_trace / origin_event_seq，
    否则详情页的重定向分支永远不可达（留痕 seq 仍渲染空页）。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    src = (root / "src/domains/runtime/routes/events.py").read_text(encoding="utf-8")
    body = src[src.index("def get_event_detail("):]
    body = body[:body.index("\ndef ", 10)]
    assert "attach_trace_origins_for(" in body, "事件详情路由未下发留痕字段"
    assert 'result["failure_info"]' in body


def test_redispatch_and_a2a_reject_trace_targets():
    """F-2：接口层必须自己拒绝留痕 seq（UI 隐藏按钮不构成语义保证）。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    src = (root / "src/domains/runtime/routes/events.py").read_text(encoding="utf-8")
    assert "def _guard_trace_target(" in src
    guard = src[src.index("def _guard_trace_target("):]
    guard = guard[:guard.index("\ndef ", 10)]
    assert 'error_code": "TRACE_EVENT_NOT_EXECUTABLE"' in guard
    assert "origin_event_seq" in guard, "拒绝时未给出原事件引导"
    red = src[src.index("def redispatch_event("):]
    red = red[:red.index("def redispatch_event_internal(")]
    assert "_guard_trace_target(seq)" in red, "重派入口未守留痕"
    a2a = src[src.index("async def a2a_redo_event("):]
    a2a = a2a[:a2a.index("\ndef ", 10)] if "\ndef " in a2a else a2a
    assert "_guard_trace_target(seq)" in a2a, "A2A 入口未守留痕"


def test_guard_rejects_trace_and_allows_real_event():
    """守卫行为：留痕 seq → 409（带原事件号）；普通事件 → 放行。"""
    from src.domains.runtime.routes import events as ev_mod

    class _Cur:
        def __init__(self, row, payload_rows=()):
            self._row = row
            self._payload_rows = payload_rows

        def execute(self, *a, **k):
            return self

        def fetchone(self):
            return self._row

        def fetchall(self):
            return self._payload_rows

        def close(self):
            return None

    class _Db:
        def __init__(self, row, payload_rows=()):
            self._cur = _Cur(row, payload_rows)

        def cursor(self, *a, **k):
            return self._cur

    real = {"event_type": "issue_opened", "source": "gitcode", "actor": "user"}
    trace = {"event_type": "runtime_retry", "source": "system", "actor": "grape-runtime"}
    orig_proxy = ev_mod._rt_db
    try:
        ev_mod._rt_db = _Db((real["event_type"], real["source"], real["actor"]))
        ev_mod._guard_trace_target(1)  # 普通事件放行

        ev_mod._rt_db = _Db((trace["event_type"], trace["source"], trace["actor"]),
                            payload_rows=[(2, '{"event_seq": 7}')])
        import pytest
        from fastapi import HTTPException
        with pytest.raises(HTTPException) as ei:
            ev_mod._guard_trace_target(2)
        assert ei.value.status_code == 409
        assert ei.value.detail["error_code"] == "TRACE_EVENT_NOT_EXECUTABLE"
        assert ei.value.detail["origin_event_seq"] == 7, "拒绝回执必须给出原事件号"
    finally:
        ev_mod._rt_db = orig_proxy


def test_public_entry_attaches_receipt_without_domain_handle():
    """A11/CS3-01 整改入口行为级回归：runtime/public 的
    attach_event_trace_origins 只递 events 列表即可完成回执装配，
    读通道由域内 _any_cursor 提供（mgmt 不再自带 runtime 句柄）。
    """
    from src.domains.runtime import public as rt_public

    cur = _FakeCursor(
        rows_by_sql=[
            ("SELECT seq, payload FROM events", [(9, '{"receipt_kind": "failed", '
                                                  '"failed_event_seq": 7}')]),
            ("SELECT id, event_seq FROM agent_tasks", []),
        ])
    events = [
        {"seq": 7, "event_type": "task_dispatch", "status": "completed"},
        {"seq": 9, "event_type": "runtime_blocked", "actor": "grape-runtime",
         "status": "completed"},
    ]

    orig_cursor = rt_public._any_cursor

    @contextlib.contextmanager
    def _fake_cursor():
        yield cur

    rt_public._any_cursor = _fake_cursor
    try:
        rt_public.attach_event_trace_origins(events)
    finally:
        rt_public._any_cursor = orig_cursor

    trace = events[1]
    assert trace["is_trace"] is True
    assert trace["receipt_kind"] == "failed", "失败回执必须携带 receipt_kind"
    assert trace["origin_event_seq"] == 7, "失败回执必须回指原执行事件"
    # 回执是终结结论而非「阻塞」留痕：不并入原事件行的 trace_marks 徽标，
    # 原执行行保持成功语义（Issue #7421）
    assert "trace_marks" not in events[0]
