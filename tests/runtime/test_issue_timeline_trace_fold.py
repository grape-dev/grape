"""系统留痕事件（runtime_retry/stalled/blocked）时间线口径。

留痕行由 record_observability_timeline 写入：source=system、actor=grape-runtime，
payload 指向原事件（event_seq）。它们没有任务、没有引擎、没有执行日志，因此：

1. 不能作为节点「最新事件」参与 compute_node_statuses 聚合（会把原节点真实状态
   覆盖成完成/失败）；
2. 流水线接口要把 payload.event_seq 回填成 origin_event_seq，并把重派次数回填到
   原事件行，供前端折叠展示。
"""
import os

os.environ.setdefault(
    "DEVOPS_DB_PATH",
    os.path.join(os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"),
)

import contextlib

from src.api.pipeline_status import STATUS_COMPLETED, compute_node_statuses


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def execute(self, sql, params=None):
        self.sql = sql
        self.params = params
        return self

    def fetchall(self):
        return self._rows

    def close(self):
        return None


class _FakeDb:
    def __init__(self, rows):
        self._cur = _FakeCursor(rows)

    def cursor(self, *args, **kwargs):
        return self._cur


def test_trace_event_types_are_the_three_system_records():
    from src.api.pipeline_status import SYSTEM_TRACE_EVENT_TYPES

    assert SYSTEM_TRACE_EVENT_TYPES == (
        "runtime_retry",
        "runtime_stalled",
        "runtime_blocked",
    )


def test_is_system_trace_event_truth_table():
    from src.api.pipeline_status import SYSTEM_TRACE_EVENT_TYPES, is_system_trace_event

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
    """生产形态：详情页 events 不带 payload（get_events 只回 files/guard_impact），
    留痕行靠 payload_loader 补查；原事件不在窗口内只补 origin、不建行。"""
    events = [
        {"seq": 100, "event_type": "pull_request_updated", "actor": "gitcode"},
        {"seq": 101, "event_type": "runtime_retry", "actor": "grape-runtime"},
        {"seq": 102, "event_type": "runtime_stalled", "actor": "grape-runtime"},
        {"seq": 103, "event_type": "runtime_blocked", "source": "system"},
    ]
    rows = {
        101: '{"event_seq": 100, "task_id": "t_new", "prior_task_id": "t_old"}',
        102: '{"event_seq": 99}',   # 原事件不在本窗口
        103: "not-json",            # 坏的 payload 不得抛
    }
    from src.api.pipeline_status import attach_trace_origins

    seen = {}

    def load(seqs):
        seen["seqs"] = sorted(seqs)
        return rows

    attach_trace_origins(events, payload_loader=load)
    by_seq = {e["seq"]: e for e in events}
    assert seen["seqs"] == [101, 102, 103]
    assert by_seq[101]["origin_event_seq"] == 100
    assert by_seq[102]["origin_event_seq"] == 99
    assert by_seq[100]["retry_count"] == 1
    assert 99 not in by_seq  # 原事件不在列表里，不凭空建行
    assert all("retry_count" not in e for e in events if e["seq"] != 100)


def test_pipeline_route_uses_same_loader_contract():
    """仓库流水线页与详情页共用 attach_trace_origins，不得各写一套。"""
    from src.domains.runtime.routes.pipeline import _attach_trace_origins

    events = [{"seq": 201, "event_type": "runtime_retry", "actor": "grape-runtime"}]
    _attach_trace_origins(_FakeDb([(201, '{"event_seq": 200}')]), contextlib.nullcontext(),
                          events)
    assert events[0]["origin_event_seq"] == 200


def test_trace_origins_loader_failure_is_silent():
    from src.api.pipeline_status import attach_trace_origins

    events = [{"seq": 301, "event_type": "runtime_retry", "actor": "grape-runtime"}]

    def boom(seqs):
        raise RuntimeError("db down")

    attach_trace_origins(events, payload_loader=boom)
    assert "origin_event_seq" not in events[0]


def test_trace_origins_inline_payload_zero_query():
    """payload 已在行内时不应该再触发补查（详情页里人工补过的行）。"""
    from src.api.pipeline_status import attach_trace_origins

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

    attach_trace_origins(events, payload_loader=load)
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
    assert "attach_trace_origins(" in body
    assert "trace_payload_loader(" in body
    assert "trace_task_seq_loader(" in body


def test_trace_origins_noop_on_empty_input():
    from src.domains.runtime.routes.pipeline import _attach_trace_origins

    events = []
    _attach_trace_origins(_FakeDb([]), contextlib.nullcontext(), events)
    assert events == []


def test_trace_kind_is_emitted_for_every_trace_row():
    """口径单一来源（CS1-11）：后端给每一行留痕下发 is_trace / trace_kind，
    前端只消费，不再维护自己的事件类型表。"""
    from src.api.pipeline_status import attach_trace_origins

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


def test_stalled_blocked_resolve_origin_by_task_id():
    """写入侧契约不一致（CS8-05）：stalled/blocked 的 payload 只有 task_id，
    必须能按 agent_tasks.id -> event_seq 反查到原事件，否则折叠落空。"""
    from src.api.pipeline_status import attach_trace_origins

    events = [
        {"seq": 500, "event_type": "agent_execution", "actor": "grape-bot"},
        {"seq": 501, "event_type": "runtime_stalled", "actor": "grape-runtime",
         "payload": {"task_id": "t_stall", "stall": {}}},
        {"seq": 502, "event_type": "runtime_blocked", "source": "system",
         "payload": {"task_id": "t_block", "blocked_reason": {}}},
        {"seq": 503, "event_type": "runtime_blocked", "source": "system",
         "payload": {"task_id": "t_missing"}},
    ]
    asked = []

    def task_loader(ids):
        asked.append(sorted(ids))
        return {"t_stall": 500, "t_block": 500}

    attach_trace_origins(events, task_seq_loader=task_loader)
    by_seq = {e["seq"]: e for e in events}
    assert asked == [["t_block", "t_missing", "t_stall"]]
    assert by_seq[501]["origin_event_seq"] == 500
    assert by_seq[502]["origin_event_seq"] == 500
    assert "origin_event_seq" not in by_seq[503]
    assert by_seq[500]["trace_marks"] == {"stalled": 1, "blocked": 1}
    assert "retry_count" not in by_seq[500]


def test_task_loader_failure_is_silent():
    from src.api.pipeline_status import attach_trace_origins

    events = [{"seq": 601, "event_type": "runtime_stalled", "actor": "grape-runtime",
               "payload": {"task_id": "t1"}}]

    def boom(ids):
        raise RuntimeError("db down")

    attach_trace_origins(events, task_seq_loader=boom)
    assert "origin_event_seq" not in events[0]


def test_payload_projection_is_never_overwritten():
    """对外投影不变（QA #5402 第三轮 F-1）：补查到的原始 payload 文本只用于解析归属，
    绝不写回 events[].payload——否则 dict 消费者会在留痕行上 `str.get` 崩整条详情。"""
    from src.api.pipeline_status import attach_trace_origins

    events = [
        {"seq": 700, "event_type": "agent_execution", "actor": "grape-bot",
         "payload": {"files": ["a.py"]}},
        {"seq": 701, "event_type": "runtime_retry", "actor": "grape-runtime",
         "payload": {"files": []}},
    ]
    raw = '{"event_seq": 700, "task_id": "t1", "prior_task_id": "t0", "engine_instance": "i-9"}'

    attach_trace_origins(events, payload_loader=lambda seqs: {701: raw})
    assert events[1]["payload"] == {"files": []}, "留痕行 payload 被原始列文本覆盖"
    assert all(isinstance(e.get("payload"), dict) for e in events), "响应内 payload 类型不一致"
    assert "task_id" not in events[1]["payload"], "原始 payload 字段泄漏到投影"
    assert events[1]["origin_event_seq"] == 700
    assert events[1]["is_trace"] is True and events[1]["trace_kind"] == "retry"
    assert events[0]["retry_count"] == 1


def test_both_routes_share_the_same_loaders():
    """补查闭包只应有一份（QA #5402 第三轮 I-1）：两条路由都注入 pipeline_status 的工厂。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    pipe = (root / "src/domains/runtime/routes/pipeline.py").read_text(encoding="utf-8")
    issues = (root / "src/domains/runtime/routes/issues.py").read_text(encoding="utf-8")
    body = issues[issues.index("def get_issue_pipeline_by_id("):]
    body = body[:body.index("\ndef ", 10)]
    for src in (pipe, body):
        assert "trace_payload_loader(" in src
        assert "trace_task_seq_loader(" in src
        assert "SELECT seq, payload FROM events" not in src, "路由里仍有重复的补查 SQL"


def test_latest_event_consumers_also_exclude_trace_rows():
    """F-2：除 compute_node_statuses 外，末节点全绿检测与 A2A 最新事件判定也按
    MAX(seq) 取最新事件——必须同口径排除留痕，否则留痕行会顶替原节点真实终态。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    center = (root / "src/domains/runtime/issues_center.py").read_text(encoding="utf-8")
    pub = (root / "src/domains/runtime/public/__init__.py").read_text(encoding="utf-8")

    body = center[center.index("def _issue_latest_event_status_by_agent("):]
    body = body[:body.index("\ndef ", 10)]
    assert "SYSTEM_TRACE_EVENT_TYPES" in body, "末节点全绿检测未排除留痕"
    assert body.count("event_type NOT IN ({_trace_ph})") == 2, "内外层只排除了一个"

    brief = pub[pub.index("def latest_event_brief("):]
    brief = brief[:brief.index("\ndef ", 10)]
    assert "SYSTEM_TRACE_EVENT_TYPES" in brief, "A2A 最新事件判定未排除留痕"
    assert "event_type NOT IN ({_trace_ph})" in brief


def test_trace_constants_are_named_not_literal():
    """CS2-01：判定用的 actor/source 用具名常量，别处复用不靠裸字符串。"""
    from src.api import pipeline_status as ps

    assert ps.TRACE_ACTOR == "grape-runtime"
    assert ps.TRACE_SOURCE == "system"
    src = __import__("pathlib").Path(
        __file__).resolve().parents[2].joinpath("src/api/pipeline_status.py").read_text(encoding="utf-8")
    body = src[src.index("def is_system_trace_event("):]
    body = body[:body.index("\ndef ", 10)]
    assert "TRACE_ACTOR" in body and "TRACE_SOURCE" in body
    assert '"grape-runtime"' not in body, "判定仍在用裸字符串"


def test_degraded_lookup_is_logged():
    """CS3-02：loader 失败要留可观测信号，不能静默吞掉。"""
    from src.api import pipeline_status as ps

    events = [{"seq": 801, "event_type": "runtime_retry", "actor": "grape-runtime"}]

    def boom(seqs):
        raise RuntimeError("db down")

    ps.attach_trace_origins(events, payload_loader=boom)
    assert "origin_event_seq" not in events[0]
    src = __import__("pathlib").Path(
        __file__).resolve().parents[2].joinpath("src/api/pipeline_status.py").read_text(encoding="utf-8")
    assert "log.debug(f\"trace origins" in src or "log.warning(f\"trace origins" in src, "降级无日志"
