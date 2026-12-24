"""上游 LLM 错误帧识别（任务假成功防线）。

锁定的行为：引擎把上游 4xx/配额/鉴权错误当 assistant 文本、exit_code=0 时，
终态不得判成功；识别必须是纯文本、可预期、对正常输出零误伤。
"""
from src.domains.runtime.engine.llm_error_frame import (
    LLM_UPSTREAM_ERROR, apply_upstream_llm_error, detect_upstream_llm_error)


def test_quota_text_is_detected():
    res = {"exit_code": 0, "text": "HTTP 403: user daily token limit exceeded "
                                   "(used: 30001203441, limit: 30000000000)"}
    assert detect_upstream_llm_error(res) == "LLM_QUOTA_EXCEEDED"


def test_invalid_key_text_is_detected():
    res = {"exit_code": 0, "text": "Authentication Fails, Your api key: ****f7c4 is invalid"}
    assert detect_upstream_llm_error(res) == "LLM_AUTH_FAILED"


def test_generic_upstream_http_error_with_vendor_hint():
    res = {"exit_code": 0, "text": "HTTP 502 upstream opengw unavailable"}
    assert detect_upstream_llm_error(res) == LLM_UPSTREAM_ERROR


def test_normal_answer_not_flagged():
    res = {"exit_code": 0, "text": "已完成变更：更新 README，并提交 PR #47。"}
    assert detect_upstream_llm_error(res) == ""


def test_http_status_without_vendor_hint_not_flagged():
    res = {"exit_code": 0, "text": "验收命令输出 HTTP 403 说明权限不足（业务结论）"}
    assert detect_upstream_llm_error(res) == ""


def test_nonzero_exit_and_existing_error_frame_ignored():
    assert detect_upstream_llm_error({"exit_code": 2, "text": "quota exceeded"}) == ""
    assert detect_upstream_llm_error({"_error": "boom", "text": "quota exceeded"}) == ""
    assert detect_upstream_llm_error({"_error_frame": True, "text": "quota exceeded"}) == ""


def test_apply_marks_failure_frame():
    res = {"exit_code": 0, "text": "HTTP 403: user daily token limit exceeded"}
    out = apply_upstream_llm_error(res)
    assert out["_error_code"] == "LLM_QUOTA_EXCEEDED"
    assert out["_error_frame"] is True
    assert out["_error"].startswith("LLM_QUOTA_EXCEEDED:")
    # 原字段保留，前端仍能看到上游原文
    assert out["text"].startswith("HTTP 403")


def test_apply_is_noop_for_normal_result():
    res = {"exit_code": 0, "text": "done"}
    assert apply_upstream_llm_error(res) == res
