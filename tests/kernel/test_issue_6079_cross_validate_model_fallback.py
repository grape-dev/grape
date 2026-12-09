"""Issue #6079：点名模型空返回/异常静默回退且 fill meta 不记实际模型。

背景：交叉验证点名备用模型（rejudge_model）调用失败（空返回/异常）时会静默回退
首判模型重答同一 prompt，且 fill meta / 回执不记录实际使用模型——重判回执冒充备用
模型意见，同模型同 prompt 重问被当作有效备用模型轮记入台账。

本用例锁定修复后契约：
  1. `chat_completion_result` 每次返回结构化 `LLMCallResult`（实际模型 + requested）。
  2. 点名模型空返回/异常时按候选池切换；非点名模型成功则
     `fallback=true` 且 `fallback_from=<点名模型>`。
  3. fill meta 记录 `per_fill_model` / `model_used`（requested vs actual）。
  4. 台账按 fallback 识别降级轮；同模型同 prompt 重问判 invalid，
     不计为有效备用模型轮；step/run 聚合 `model_used`。
  5. `chat_completion` 保持单端点语义，不获得未记录的多 provider 回退。
"""
from __future__ import annotations

import pytest

import src.kernel.llm as llm


CFG = {
    "model": {
        "default": "deepseek-v4.1-flash-1017",
        "base_url": "https://gw.example.com/v1",
        "api_key": "test-primary",
    },
    "fallback_providers": [
        {
            "provider": "custom",
            "model": "glm-5.3",
            "base_url": "https://gw.example.com/v1",
            "api_key": "test-fallback",
        }
    ],
}


@pytest.fixture()
def cfg(monkeypatch):
    monkeypatch.setattr(llm, "load_hermes_config", lambda: dict(CFG))
    return CFG


def _patch_call(monkeypatch, handler):
    def _fake(**kwargs):
        return handler(kwargs["model"], kwargs["base_url"])

    monkeypatch.setattr(llm, "_do_chat_completion", _fake)


def test_named_model_success_records_actual_without_fallback(cfg, monkeypatch):
    _patch_call(monkeypatch, lambda model, url: "answer" if model == "glm-5.3" else "")

    res = llm.chat_completion_result("prompt", force_model="glm-5.3")

    assert res.text == "answer"
    assert res.model_used == "glm-5.3"
    assert res.requested_model == "glm-5.3"
    assert res.fallback is False
    assert res.fallback_from == ""


def test_named_model_empty_response_falls_back_to_first_judge_and_flags(cfg, monkeypatch):
    _patch_call(monkeypatch,
                lambda model, url: "" if model == "glm-5.3" else "first-judge answer")

    res = llm.chat_completion_result("prompt", force_model="glm-5.3")

    assert res.text == "first-judge answer"
    assert res.model_used == "deepseek-v4.1-flash-1017"
    assert res.requested_model == "glm-5.3"
    assert res.fallback is True
    assert res.fallback_from == "glm-5.3"
    # fill meta：requested vs actual 均可追溯（Issue #6079 验收 1/2）
    record = llm.build_fill_record(res, "prompt")
    assert record["model_used"] == "deepseek-v4.1-flash-1017"
    assert record["per_fill_model"] == {
        "requested": "glm-5.3",
        "actual": "deepseek-v4.1-flash-1017",
        "fallback": True,
        "fallback_from": "glm-5.3",
    }


def test_named_model_exception_falls_back_and_flags(cfg, monkeypatch):
    def handler(model, url):
        if model == "glm-5.3":
            raise llm.LLMRequestError("HTTP 502")
        return "ok"

    _patch_call(monkeypatch, handler)

    res = llm.chat_completion_result("prompt", force_model="glm-5.3")

    assert res.model_used == "deepseek-v4.1-flash-1017"
    assert res.fallback is True
    assert res.fallback_from == "glm-5.3"


def test_all_candidates_fail_raises(cfg, monkeypatch):
    def handler(model, url):
        if model == "glm-5.3":
            return ""
        raise llm.LLMRequestError("boom")

    _patch_call(monkeypatch, handler)

    with pytest.raises(llm.LLMRequestError):
        llm.chat_completion_result("prompt", force_model="glm-5.3")


def test_chat_completion_backward_compatible_returns_text(cfg, monkeypatch):
    _patch_call(monkeypatch, lambda model, url: "hello")

    assert llm.chat_completion("prompt") == "hello"


def test_chat_completion_does_not_retry_across_providers(cfg, monkeypatch):
    # 显式收窄 scope：既有单端点调用方不会获得未记录的跨 provider 回退。
    def handler(model, url):
        if model == "glm-5.3":
            raise llm.LLMRequestError("HTTP 502")
        return "should-not-be-used"

    _patch_call(monkeypatch, handler)

    with pytest.raises(llm.LLMRequestError):
        llm.chat_completion("prompt", force_model="glm-5.3")


def test_same_model_same_prompt_reask_via_real_calls_marked_invalid(cfg, monkeypatch):
    # 可达路径：首判模型已就同一 prompt 答过；点名模型失败后回退首判模型重答同一
    # prompt —— 生产 `chat_completion_result` 会真实产出这种回退记录。
    _patch_call(monkeypatch,
                lambda model, url: "first-judge answer" if model != "glm-5.3" else "")

    first = llm.chat_completion_result("same prompt")
    reask = llm.chat_completion_result("same prompt", force_model="glm-5.3")

    rows = llm.classify_fill_rounds([
        llm.build_fill_record(first, "same prompt"),
        llm.build_fill_record(reask, "same prompt"),
    ])

    assert rows[0]["status"] == llm.FILL_STATUS_VALID
    assert rows[1]["status"] == llm.FILL_STATUS_INVALID
    assert rows[1]["invalid_reason"] == "same_model_same_prompt_reask"
    assert rows[1][llm.COUNT_AS_BACKUP_ROUND] is False


def test_degraded_fallback_round_not_counted_as_valid_backup(cfg, monkeypatch):
    # 回退到不同模型 = 降级轮，不计有效备用模型轮。
    _patch_call(monkeypatch,
                lambda model, url: "first-judge answer" if model != "glm-5.3" else "")

    res = llm.chat_completion_result("prompt-y", force_model="glm-5.3")
    row = llm.classify_fill_rounds([llm.build_fill_record(res, "prompt-y")])[0]

    assert row["status"] == llm.FILL_STATUS_DEGRADED
    assert row[llm.COUNT_AS_BACKUP_ROUND] is False


def test_aggregate_model_used_records_actual_models_and_counts():
    records = [
        llm.build_fill_record(
            llm.LLMCallResult("a", "glm-5.3", "glm-5.3"), "p1"),
        llm.build_fill_record(
            llm.LLMCallResult(
                "b", "deepseek", "glm-5.3", fallback=True, fallback_from="glm-5.3"),
            "p2"),
        llm.build_fill_record(
            llm.LLMCallResult("a", "glm-5.3", "glm-5.3"), "p1"),
    ]

    agg = llm.aggregate_model_used(records)

    assert agg["model_used"] == ["glm-5.3", "deepseek"]
    assert agg["valid_model_used"] == ["glm-5.3"]
    assert agg["valid_backup_round_count"] == 1
    assert agg["degraded_round_count"] == 1
    assert agg["invalid_round_count"] == 1