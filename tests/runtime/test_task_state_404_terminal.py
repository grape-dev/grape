"""任务级 404 的终态语义（2026-12-03 外部 worker 404 风暴）。

现象：任务被接管/回收后，原 worker 上的幽灵会话仍按 0.5s 窗口重投消息；
服务端 task_access 归属校验回 ``404 {"detail": "not found"}``（Issue #4422 故意
与「任务不存在」同形），客户端把它当成「网络错误」→ 保留批次下个窗口再投，
sid 看门狗又把「拿不到状态」当「查询失败跳过」→ 幽灵永不清理，峰值 200+ QPS、
每 5 分钟 7 万条 404、同时刷出等量的 access warn 与 cross_runtime warn。

修复口径：``get_task_state`` 三态返回（状态串 / TASK_NOT_FOUND / 空串=网络错误），
两个看门狗与消息上报据此把「任务不是我的」按终态收掉；网络错误语义保持不变。
"""
import asyncio
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine.client import (
    TASK_NOT_FOUND,
    RuntimeClient,
)

TASK_SCOPED_404 = '{"detail":"not found"}'   # task_access._deny()
ROUTE_MISSING_404 = '{"detail":"Not Found"}'  # 路由不存在 / 旧服务端


@pytest.fixture(autouse=True)
def _isolated_uid_file(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_WORKER_UID_FILE", str(tmp_path / "uids.json"))


def _client():
    return RuntimeClient("http://server", "rta_tok")


def _stub_request(client, monkeypatch, *, returns=None, error=None):
    """把 _request 换成固定结果；顺带复刻真实实现的 error_sink 写入语义。"""
    async def _fake(method, path, body=None, retries=4, error_sink=None, session=None):
        if error is not None:
            if error_sink is not None:
                error_sink.clear()
                error_sink.update(error)
            client.last_http_error = dict(error)
            return None
        return returns
    monkeypatch.setattr(client, "_request", _fake)


def test_task_scoped_404_maps_to_not_found(monkeypatch):
    """归属校验 404 → TASK_NOT_FOUND（终态），不是空串。"""
    c = _client()
    _stub_request(c, monkeypatch, error={"status": 404, "text": TASK_SCOPED_404})
    assert asyncio.run(c.get_task_state("t_abc")) == TASK_NOT_FOUND


def test_route_missing_404_stays_unknown(monkeypatch):
    """路由不存在/旧服务端（大写 Not Found）不得判死，仍按「本轮查不到」处理。"""
    c = _client()
    _stub_request(c, monkeypatch, error={"status": 404, "text": ROUTE_MISSING_404})
    assert asyncio.run(c.get_task_state("t_abc")) == ""


def test_blank_404_stays_unknown(monkeypatch):
    c = _client()
    _stub_request(c, monkeypatch, error={"status": 404, "text": ""})
    assert asyncio.run(c.get_task_state("t_abc")) == ""


def test_truncated_non_json_task_scoped_404_is_terminal(monkeypatch):
    """非 JSON 404 body（网关改写 / 200 字符截断断了 JSON）仍须判终态。

    兜底分支的 needle 与 haystack 必须同一归一化：haystack 去掉空格后是
    "notfound"，needle 若仍带空格则恒不命中，幽灵重投在这条边缘路径上复发。
    """
    c = _client()
    _stub_request(c, monkeypatch, error={"status": 404, "text": '{"detail": "not found"'})
    assert asyncio.run(c.get_task_state("t_abc")) == TASK_NOT_FOUND


def test_non_json_route_missing_404_stays_unknown(monkeypatch):
    c = _client()
    _stub_request(c, monkeypatch, error={"status": 404, "text": '{"detail": "Not Found"'})
    assert asyncio.run(c.get_task_state("t_abc")) == ""


def test_network_error_stays_unknown(monkeypatch):
    """网络错误/重试耗尽（status=0）→ 空串，调用方跳过而不是杀任务。"""
    c = _client()
    _stub_request(c, monkeypatch, error={"status": 0, "text": "retries exhausted"})
    assert asyncio.run(c.get_task_state("t_abc")) == ""


def test_running_state_passthrough(monkeypatch):
    c = _client()
    _stub_request(c, monkeypatch, returns={"status": "running"})
    assert asyncio.run(c.get_task_state("t_abc")) == "running"


def test_report_messages_stops_on_task_scoped_404(monkeypatch):
    """上报吃到归属 404 → 返回 None（终态），不再保留批次重投。"""
    c = _client()
    _stub_request(c, monkeypatch, error={"status": 404, "text": TASK_SCOPED_404})
    assert asyncio.run(c.report_messages("t_abc", [{"type": "log", "data": "x"}])) is None


def test_report_messages_keeps_retry_on_network_error(monkeypatch):
    """真网络错误仍是 {}（可重试），行为不回退。"""
    c = _client()
    _stub_request(c, monkeypatch, error={"status": 0, "text": "retries exhausted"})
    assert asyncio.run(c.report_messages("t_abc", [{"type": "log", "data": "x"}])) == {}


def test_report_messages_stops_when_state_says_terminal(monkeypatch):
    """404 但 body 无法判定归属时，回落到 /state 查询：拿到终态同样中断。"""
    c = _client()
    calls = []

    async def _fake(method, path, body=None, retries=4, error_sink=None, session=None):
        calls.append(path)
        if path.endswith("/messages"):
            if error_sink is not None:
                error_sink.update({"status": 404, "text": ROUTE_MISSING_404})
            return None
        return {"status": "completed"}

    monkeypatch.setattr(c, "_request", _fake)
    assert asyncio.run(c.report_messages("t_abc", [{"type": "log", "data": "x"}])) is None
    assert any(p.endswith("/state") for p in calls)


def _members_of_in_tuples(src: str, key: str) -> set[str]:
    """AST 取 `Name in (常量...)` 比较元组的字符串成员（不依赖源码写法/换行）。"""
    import ast

    members: set[str] = set()
    for node in ast.walk(ast.parse(src)):
        if not isinstance(node, ast.Compare) or not isinstance(node.left, ast.Name):
            continue
        if node.left.id != key:
            continue
        for op, comp in zip(node.ops, node.comparators):
            if isinstance(op, ast.In) and isinstance(comp, ast.Tuple):
                members.update(
                    e.value for e in comp.elts
                    if isinstance(e, ast.Constant) and isinstance(e.value, str)
                )
    return members


def test_watchdogs_treat_not_found_as_terminal():
    """两个看门狗（僵尸回收 / sid 看门狗）都必须把 not_found 放进终态集合。

    AST 级守卫：get_task_state 新语义只有被消费方接住才生效，漏接即回到无限重试；
    断言比较元组的字符串成员，agent.py 的格式/换行重排不会造成假红。
    """
    from src.domains.runtime.engine import agent as agent_mod

    with open(agent_mod.__file__, encoding="utf-8") as fh:
        src = fh.read()
    assert "not_found" in _members_of_in_tuples(src, "_zstate")
    assert "not_found" in _members_of_in_tuples(src, "_state")


def test_cloud_worker_uses_task_not_found_constant():
    """心跳中断比较必须消费常量而非字面量，常量改值时不会静默失配。"""
    import ast

    from src.domains.runtime.engine import cloud_worker as cw_mod

    with open(cw_mod.__file__, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    hits = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Compare)
        and any(
            isinstance(op, ast.In) and isinstance(comp, ast.Tuple)
            and any(isinstance(e, ast.Name) and e.id == "TASK_NOT_FOUND" for e in comp.elts)
            for op, comp in zip(node.ops, node.comparators)
        )
    ]
    assert hits, "cloud_worker 心跳未消费 TASK_NOT_FOUND 常量"


def test_task_access_deny_body_matches_client_judgement():
    """跨层契约：服务端 task_access._deny 的 404 body 必须被客户端判为终态。

    客户端判定依赖人读文案 detail="not found"（无机器可读错误码）。这条用例把
    「服务端拒绝 body ↔ 客户端终态判定」锁在一起：任一侧改文案/大小写即红。
    """
    import json as _json

    from fastapi import HTTPException

    from src.domains.runtime import task_access

    with pytest.raises(HTTPException) as ei:
        task_access._deny("t_abc", 7, "cross_runtime")
    exc = ei.value
    assert exc.status_code == 404
    # FastAPI 把 detail 原样序列化为 {"detail": <detail>}
    assert RuntimeClient._is_task_scoped_404(404, _json.dumps({"detail": exc.detail})) is True
    # 反例：Starlette 路由不存在形态（大写 Not Found）不得被判死
    assert RuntimeClient._is_task_scoped_404(404, _json.dumps({"detail": "Not Found"})) is False
