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



def test_missing_payload_builds_prompt_without_keyerror():
    from src.kernel.prompt_builder import build_devops_agent_prompt

    evt = {k: v for k, v in A2A_EVT.items() if k != "payload"}
    prompt = build_devops_agent_prompt(evt, [], "", ["coding"], agent_type="coding")

    assert prompt
    assert "## Task Issue: 6204" in prompt
    assert "## Prior Agent Processing Summary" in prompt
    assert "## Event Payload Missing" in prompt


@pytest.mark.parametrize("bad_payload", [None, "not-a-dict", ["x"], 0])
def test_non_dict_payload_does_not_raise_attributeerror(bad_payload):
    from src.kernel.prompt_builder import build_devops_agent_prompt

    evt = dict(A2A_EVT, payload=bad_payload)
    prompt = build_devops_agent_prompt(evt, [], "", ["coding"], agent_type="coding")

    assert prompt
    assert "## Task Issue: 6204" in prompt
    assert "## Event Payload Missing" in prompt


def test_missing_repository_and_source_do_not_raise_keyerror():
    from src.kernel.prompt_builder import build_devops_agent_prompt

    evt = {k: v for k, v in A2A_EVT.items() if k not in ("repository", "source", "repo_key")}
    prompt = build_devops_agent_prompt(evt, [], "", ["coding"], agent_type="coding")

    assert prompt
    assert "## Task Issue: 6204" in prompt


def test_missing_repository_without_repo_key_keeps_prompt_buildable():
    from src.kernel.prompt_builder import build_devops_agent_prompt

    evt = {k: v for k, v in A2A_EVT.items() if k not in ("repository", "source", "repo_key")}
    prompt = build_devops_agent_prompt(evt, [], "", ["coding"], agent_type="coding")

    assert prompt.strip()


def test_payload_present_behavior_unchanged():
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
    from src.kernel.prompt_builder import _pr_number_from_event

    assert not _pr_number_from_event({"type": "a2a_event"})
    assert not _pr_number_from_event({"type": "a2a_event", "payload": None})
    assert not _pr_number_from_event({"type": "a2a_event", "payload": "x"})
    assert _pr_number_from_event({"payload": {"pr_number": 12}}) == "12"



def test_failure_fields_carry_all_locator_dimensions():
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
    from src.domains.runtime.pipeline.event_pipeline import _prompt_build_failure_fields

    fields = _prompt_build_failure_fields(
        "gitcode:owner/repo", 7, "1", "", {"event_type": "issue_opened"},
        AttributeError("boom"))

    assert fields["missing_key"] == "-"
    assert fields["error"] == "AttributeError"
    assert fields["agent_type"] == "-"
    assert fields["event_type"] == "issue_opened"


def test_enqueue_failure_log_statement_carries_all_placeholders():
    from src.domains.runtime.pipeline import event_pipeline as ep

    src = inspect.getsource(ep._enqueue_pipeline_task)
    assert "Pipeline enqueue: prompt build failed" in src
    for field in ("repo_key=%s", "issue_id=%s", "seq=%s", "event_type=%s",
                  "agent_type=%s", "missing_key=%s"):
        assert field in src, f"入队失败日志缺少定位字段 {field}"


def test_enqueue_prompt_failure_logs_locator_and_fails_event(monkeypatch):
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
