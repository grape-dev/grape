"""Issue #6204 回归：prompt 构建的 payload 缺省容错 + 入队失败日志可定位字段。

背景（Spec: Issue #6204）：devops 类事件（A2A 交办、队列补派等合成事件）可能不带
``payload`` 键，或 ``payload`` 为 ``None`` / 非 dict。``build_devops_agent_prompt()``
此前以裸键读取 ``evt['payload']`` / ``evt['repository']``，缺键即抛
``KeyError('payload')``，被 ``_enqueue_pipeline_task()`` 的 prompt 构建 try/except
捕获后 ``return ""``——任务行不建、静默丢失；日志只剩裸异常文本 ``'payload'``，
无法定位到具体仓库 / 任务。

本用例覆盖：
1. 无 payload / 无 repository / 无 source 的事件调用 builder 不抛 KeyError；
2. payload 为 None / 非 dict 时不抛 AttributeError；
3. 空 payload 时 prompt 显式标注 payload 缺失（不静默）；
4. 入队失败日志字段（repo_key / issue_id / seq / event_type / agent_type /
   缺失键名）由 `_prompt_build_failure_fields` 提供，且失败分支确实打点输出。

跑法：``python3 -m pytest -q tests/kernel/test_issue_6204_prompt_payload_fallback.py``
"""
from __future__ import annotations

import inspect

import pytest

RK = "gitcode:owner/repo"

A2A_EVT = {
    "type": "a2a_event",
    "repository": "owner/repo",
    "source": "gitcode",
    "repo_key": RK,
    "issue_id": "6204",
    "_a2a_context": "上一位 Agent 的处理摘要：已完成可行性分析。",
}


# --------------------------------------------------------------------- builder

def test_missing_payload_builds_prompt_without_keyerror():
    """无 payload 键的 A2A 事件：旧实现抛 KeyError('payload')（任务静默丢失）。"""
    from src.kernel.prompt_builder import build_devops_agent_prompt

    evt = {k: v for k, v in A2A_EVT.items() if k != "payload"}
    prompt = build_devops_agent_prompt(evt, [], "", ["coding"], agent_type="coding")

    assert prompt
    # A2A 段落仍在（Issue 定位信息不因 payload 缺失丢失）
    assert "## Task Issue: 6204" in prompt
    assert "## Prior Agent Processing Summary" in prompt
    # 缺失显式标注，不静默
    assert "## Event Payload Missing" in prompt


@pytest.mark.parametrize("bad_payload", [None, "not-a-dict", ["x"], 0])
def test_non_dict_payload_does_not_raise_attributeerror(bad_payload):
    """payload 为 None / 非 dict：此前 `evt.get("payload", {}).get(...)` 抛 AttributeError。"""
    from src.kernel.prompt_builder import build_devops_agent_prompt

    evt = dict(A2A_EVT, payload=bad_payload)
    prompt = build_devops_agent_prompt(evt, [], "", ["coding"], agent_type="coding")

    assert prompt
    assert "## Task Issue: 6204" in prompt
    assert "## Event Payload Missing" in prompt


def test_missing_repository_and_source_do_not_raise_keyerror():
    """repository / source 缺键：同函数内 `evt['source']:evt['repository']` 拼接曾裸读。"""
    from src.kernel.prompt_builder import build_devops_agent_prompt

    evt = {k: v for k, v in A2A_EVT.items() if k not in ("repository", "source", "repo_key")}
    prompt = build_devops_agent_prompt(evt, [], "", ["coding"], agent_type="coding")

    assert prompt
    assert "## Task Issue: 6204" in prompt


def test_missing_repository_without_repo_key_keeps_prompt_buildable():
    """无 repository 且无 repo_key（repo_key 落空串）：下游段降级但不抛异常。"""
    from src.kernel.prompt_builder import build_devops_agent_prompt

    evt = {k: v for k, v in A2A_EVT.items() if k not in ("repository", "source", "repo_key")}
    prompt = build_devops_agent_prompt(evt, [], "", ["coding"], agent_type="coding")

    assert prompt.strip()


def test_payload_present_behavior_unchanged():
    """payload 存在时语义不变：Issue 段落无「payload 缺失」标注，标题/正文照常注入。"""
    from src.kernel.prompt_builder import build_devops_agent_prompt

    evt = {
        "type": "issue_opened",
        "repository": "owner/repo",
        "source": "gitcode",
        "repo_key": RK,
        "issue_id": "1",
        "payload": {"issue": {"number": 1, "title": "T", "body": "B"}},
    }
    prompt = build_devops_agent_prompt(evt, [], "", ["vod"], agent_type="vod")

    assert "## Event Payload Missing" not in prompt
    assert "#1 on owner/repo" in prompt


def test_pr_number_helper_tolerates_missing_payload():
    """`_pr_number_from_event` 同源兜底：payload 缺失/None/非 dict 时返回空值。

    该 helper 无命中时以隐式 ``None`` 收尾（既有语义），此处只断言「不抛异常且
    无 PR 号」，不改变其返回类型。
    """
    from src.kernel.prompt_builder import _pr_number_from_event

    assert not _pr_number_from_event({"type": "a2a_event"})
    assert not _pr_number_from_event({"type": "a2a_event", "payload": None})
    assert not _pr_number_from_event({"type": "a2a_event", "payload": "x"})
    # 正常路径不回退
    assert _pr_number_from_event({"payload": {"pr_number": 12}}) == "12"


# ------------------------------------------------------- enqueue failure fields

def test_failure_fields_carry_all_locator_dimensions():
    """入队失败字段：repo_key/issue_id/seq/event_type/agent_type + 缺失键名。"""
    from src.domains.runtime.pipeline.event_pipeline import _prompt_build_failure_fields

    fields = _prompt_build_failure_fields(
        "gitcode:owner/repo", 189060, "#6204", "coding",
        {"type": "a2a_event"}, KeyError("payload"))

    assert fields == {
        "repo_key": "gitcode:owner/repo",
        "issue_id": "#6204",
        "seq": 189060,
        "event_type": "a2a_event",
        "agent_type": "coding",
        "error": "KeyError",
        "missing_key": "payload",
    }


def test_failure_fields_non_keyerror_marks_missing_key_absent():
    """非 KeyError（如 AttributeError）不伪造缺失键名，记 `-`。"""
    from src.domains.runtime.pipeline.event_pipeline import _prompt_build_failure_fields

    fields = _prompt_build_failure_fields(
        "gitcode:owner/repo", 7, "1", "", {"event_type": "issue_opened"},
        AttributeError("boom"))

    assert fields["missing_key"] == "-"
    assert fields["error"] == "AttributeError"
    assert fields["agent_type"] == "-"
    assert fields["event_type"] == "issue_opened"


def test_enqueue_failure_log_statement_carries_all_placeholders():
    """源级守卫：入队失败分支的日志必须带全部定位字段，防止回退为裸异常文本。"""
    from src.domains.runtime.pipeline import event_pipeline as ep

    src = inspect.getsource(ep._enqueue_pipeline_task)
    assert "Pipeline enqueue: prompt build failed" in src
    for field in ("repo_key=%s", "issue_id=%s", "seq=%s", "event_type=%s",
                  "agent_type=%s", "missing_key=%s"):
        assert field in src, f"入队失败日志缺少定位字段 {field}"


def test_enqueue_prompt_failure_logs_locator_and_fails_event(monkeypatch):
    """行为级：prompt 构建抛 KeyError 时，日志含定位字段且任务显式失败（不静默丢失）。"""
    from src.domains.runtime.pipeline import event_pipeline as ep

    logged: list[str] = []
    failed: list[str] = []

    class _Recorder:
        def warning(self, msg, *args, **_kw):
            logged.append(msg % args if args else msg)

        def info(self, *_a, **_kw):
            pass

        def debug(self, *_a, **_kw):
            pass

    def _boom(*_a, **_kw):
        raise KeyError("payload")

    monkeypatch.setattr(ep, "log", _Recorder())
    monkeypatch.setattr(ep, "_fail_event", lambda seq, reason: failed.append(reason))
    monkeypatch.setattr(ep, "init_event_json", lambda *a, **kw: None, raising=False)
    monkeypatch.setattr("src.kernel.prompt_builder.build_devops_agent_prompt", _boom)
    monkeypatch.setattr(ep, "verify_skill_materializable",
                        lambda *a, **kw: (True, "", 0), raising=False)

    evt = dict(A2A_EVT)
    ep._enqueue_pipeline_task(
        RK, 189060, "coding", "", "", evt, 0, "", 1, issue_id="#6204")

    assert logged, "prompt 构建失败未打点"
    line = next(x for x in logged if "prompt build failed" in x)
    for token in ("repo_key=gitcode:owner/repo", "issue_id=#6204", "seq=189060",
                  "event_type=a2a_event", "agent_type=coding", "error=KeyError",
                  "missing_key=payload"):
        assert token in line, line
    assert failed, "prompt 构建失败未走显式失败路径（任务会静默丢失）"
    assert "missing_key=payload" in failed[0]